"""Transactional Core file storage and bounded ZIP reading."""

import json
import ntpath
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from struct import unpack_from
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from pydantic import ValidationError

from inkcre_core.business.info_base.storage.postgresql import PostgreSQLBlobPointer
from inkcre_core.business.source.config import POSTGRESQL_BINARY_STORAGE_ID
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata

FILE_RESOLVER = "core.file.v1"
ZIP_MEMBER = "core.zip.member"
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_ZIP_MEMBERS = 128
MAX_ZIP_BYTES = 32 * 1024 * 1024


class FileError(ValueError):
  def __init__(self, message: str, *, reason: str = "file_rejected"):
    super().__init__(message)
    self.reason = reason


async def store_file(
  graph: GraphUnitOfWork, data: bytes, filename: str, media_type: str | None = None
) -> BlockModel:
  return await graph.blocks.create(
    _file_form(await graph.storage.create_blob(data), len(data), filename, media_type)
  )


async def upload_file(
  data: bytes, filename: str, media_type: str
) -> tuple[BlockModel, bool]:
  metadata = json.dumps([filename, media_type, sha256(data).hexdigest()])
  origin = f"core.upload:{sha256(metadata.encode()).hexdigest()}"
  async with graph_uow() as graph:
    await graph.blocks.acquire_transaction_lock(origin)
    for block in await graph.blocks.get_by_file_origin(origin, lock=True):
      if block.resolver != FILE_RESOLVER or block.storage != POSTGRESQL_BINARY_STORAGE_ID:
        continue
      current = block.file_metadata
      if (
        current is None or current.filename != filename or current.media_type != media_type
      ):
        continue
      try:
        pointer = PostgreSQLBlobPointer.model_validate_json(block.storage_pointer)
      except ValidationError:
        continue
      raw = await graph.storage.read_blob(pointer.blob_id, max_bytes=len(data), lock=True)
      if raw == data:
        return block, True
    blob = await graph.storage.create_blob(data)
    block = await graph.blocks.create(
      _file_form(blob, len(data), filename, media_type, origin=origin)
    )
    return block, False


async def resolve_file(graph: GraphUnitOfWork, block_id: int) -> BlockModel:
  block = await graph.blocks.get(block_id)
  if block is None:
    raise FileError(f"File or attachment block {block_id} not found", reason="missing_file")
  if _is_core_file(block):
    return block
  candidates = {
    link.to_block_id: target
    for link, target in await graph.relations.get_outgoing_blocks((block_id,), "content")
    if _is_core_file(target)
  }
  if len(candidates) == 1:
    return next(iter(candidates.values()))
  if candidates:
    ids = ", ".join(str(target) for target in sorted(candidates))
    raise FileError(
      f"Block {block_id} links to multiple files ({ids}); pass one file ID",
      reason="ambiguous_file",
    )
  raise FileError(
    f"Block {block_id} has no linked file. For a mail attachment, call "
    f'invoke_resolver_methods with {{"calls":[{{"block":{block_id},'
    '"method":"get_solved_content","arguments":{"materialize_missing":true}}]}. '
    "Retry with the same attachment ID.",
    reason="missing_file",
  )


def _is_core_file(block: BlockModel) -> bool:
  return block.storage is not None and block.resolver.startswith("core.")


def _file_form(
  blob: UUID,
  size: int,
  filename: str,
  media_type: str | None = None,
  *,
  origin: str | None = None,
) -> BlockForm:
  pointer = PostgreSQLBlobPointer(blob_id=blob)
  metadata = FileMetadata(
    filename=filename, size=size, media_type=media_type, origin=origin
  )
  return BlockForm(
    storage=POSTGRESQL_BINARY_STORAGE_ID,
    resolver=FILE_RESOLVER,
    content=metadata.wrap(pointer.model_dump_json()),
  )


async def read_file(
  graph: GraphUnitOfWork,
  block: BlockModel,
  *,
  max_bytes: int = MAX_FILE_BYTES,
  refresh: bool = False,
) -> bytes:
  if not _is_core_file(block):
    raise FileError("Expected a storage-backed Core file block", reason="missing_file")
  metadata = block.file_metadata
  if metadata and metadata.size is not None and metadata.size > max_bytes:
    raise FileError(f"File exceeds {max_bytes} bytes", reason="file_size")
  if block.storage == POSTGRESQL_BINARY_STORAGE_ID:
    pointer = PostgreSQLBlobPointer.model_validate_json(block.storage_pointer)
    raw = await graph.storage.read_blob(pointer.blob_id, max_bytes=max_bytes)
  else:
    raw = await block.get_hydrated_content(refresh=refresh)
  if not isinstance(raw, bytes) or len(raw) > max_bytes:
    raise FileError(f"File is unavailable as bytes or exceeds {max_bytes} bytes")
  return raw


@dataclass(frozen=True)
class ZipMember:
  name: str
  data: bytes


async def store_members(
  graph: GraphUnitOfWork, members: Sequence[ZipMember]
) -> tuple[BlockModel, ...]:
  blobs = await graph.storage.create_blobs([member.data for member in members])
  return await graph.blocks.create_many(
    _file_form(blob, len(member.data), member.name)
    for blob, member in zip(blobs, members, strict=True)
  )


def _check_directory(raw: bytes) -> None:
  # Bound central-directory allocation before either ZIP reader opens it.
  # A classic end record may follow at most 65535 comment bytes.
  end = raw.rfind(b"PK\x05\x06", max(0, len(raw) - 65557))
  if end < 0 or len(raw) - end < 22:
    raise FileError("Invalid or damaged ZIP", reason="invalid_archive")
  disk, first_disk, on_disk, count, directory_bytes = unpack_from("<HHHHI", raw, end + 4)
  if end >= 20 and raw[end - 20 : end - 16] == b"PK\x06\x07":
    raise FileError("ZIP64 central directories are unsupported")
  if disk or first_disk or on_disk != count:
    raise FileError("Multi-volume ZIP is unsupported")
  if count > MAX_ZIP_MEMBERS:
    raise FileError("ZIP exceeds 128 members", reason="file_size")
  if directory_bytes > 512 * 1024:
    raise FileError("ZIP directory exceeds 512 KiB", reason="file_size")


def _check_zip_limits(entries) -> None:
  if len(entries) > MAX_ZIP_MEMBERS:
    raise FileError("ZIP exceeds 128 members", reason="file_size")
  if any(entry.file_size > MAX_FILE_BYTES for entry in entries):
    raise FileError("A ZIP member exceeds 16 MiB", reason="file_size")
  if sum(entry.file_size for entry in entries) > MAX_ZIP_BYTES:
    raise FileError("ZIP expands beyond 32 MiB", reason="file_size")


def workbook_zip(raw: bytes) -> BytesIO:
  """Give the spreadsheet reader a bounded package with uncompressed members."""
  _check_directory(raw)
  safe = BytesIO()
  with ZipFile(BytesIO(raw)) as archive, ZipFile(safe, "w") as output:
    entries = archive.infolist()
    _check_zip_limits(entries)
    for entry in entries:
      if entry.flag_bits & 1 or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
        raise FileError("Spreadsheet package uses unsupported ZIP options")
      with archive.open(entry) as stream, output.open(entry.filename, "w") as target:
        copied = 0
        while chunk := stream.read(64 * 1024):
          copied += len(chunk)
          if copied > entry.file_size:
            raise FileError("Spreadsheet member has an invalid expanded size")
          target.write(chunk)
        if copied != entry.file_size:
          raise FileError("Spreadsheet member has an invalid expanded size")
  safe.seek(0)
  return safe


def _member_name(entry) -> str:
  name = entry.filename
  if not entry.flag_bits & 0x800:
    legacy = name.encode("cp437")
    for encoding in ("utf-8", "gb18030"):
      try:
        name = legacy.decode(encoding)
      except UnicodeDecodeError:
        continue
      break
  # No member name is ever used to construct or open a path.
  name = ntpath.basename(name)
  if not name or name in {".", ".."} or not name.isprintable():
    raise FileError("ZIP has an invalid member name")
  return name


def unzip(raw: bytes, password: bytes | None) -> list[ZipMember]:
  from pyzipper import AESZipFile
  from pyzipper.zipfile import BadZipFile as AESBadZipFile

  _check_directory(raw)
  try:
    with AESZipFile(BytesIO(raw)) as archive:
      entries = archive.infolist()
      _check_zip_limits(entries)
      result = []
      total = 0
      for entry in entries:
        mode = entry.external_attr >> 16
        if entry.is_dir():
          continue
        if stat.S_IFMT(mode) not in {0, stat.S_IFREG}:
          raise FileError("ZIP contains a non-regular file")
        if entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
          raise FileError("ZIP compression method is unsupported")
        encrypted = bool(entry.flag_bits & 1)
        if encrypted and not password:
          raise FileError(
            "ZIP password is required. Ask the user for it in the conversation "
            "and retry with the tool-level password field.",
            reason="password_required",
          )
        try:
          with archive.open(entry, pwd=password) as stream:
            limit = min(MAX_FILE_BYTES, MAX_ZIP_BYTES - total)
            data = stream.read(limit + 1)
        except RuntimeError:
          if encrypted:
            raise FileError(
              "Incorrect ZIP password. Ask the user to confirm it and "
              "retry with the tool-level password field.",
              reason="incorrect_password",
            ) from None
          raise
        if len(data) > limit or len(data) != entry.file_size:
          raise FileError("ZIP member has an invalid expanded size")
        result.append(ZipMember(_member_name(entry), data))
        total += len(data)
      if not result:
        raise FileError("ZIP has no files")
      return result
  except (AESBadZipFile, BadZipFile, EOFError, RuntimeError, NotImplementedError, OSError):
    raise FileError("Invalid or damaged ZIP", reason="invalid_archive") from None
