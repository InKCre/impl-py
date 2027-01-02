"""Transactional Core file storage and bounded ZIP reading."""

import asyncio
import json
import ntpath
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from struct import unpack_from
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from inkcre_core.libs.obsrv.telemetry import operation


from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.storage import (
  StorageManager,
  WritableStorage,
  PostgreSQLBinaryStorage,
)
from inkcre_core.business.info_base.storage.external import ExternalWritableStorage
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


class FileStorageConfig(BaseModel):
  model_config = ConfigDict(extra="forbid", strict=True)
  default_storage: int = POSTGRESQL_BINARY_STORAGE_ID


FILE_CONFIG_KEY = "core.files"
DeploymentConfigManager.register_schema(
  "core.files.config.v1", FileStorageConfig, keys=(FILE_CONFIG_KEY,)
)


async def _destination(graph: GraphUnitOfWork) -> int:
  config = await graph.configuration.get(FILE_CONFIG_KEY)
  if config is None:
    return POSTGRESQL_BINARY_STORAGE_ID
  value = DeploymentConfigManager.restore_record(config)
  if not isinstance(value, FileStorageConfig):
    raise ValueError("Unexpected core.files configuration schema")
  return value.default_storage


async def _write(graph: GraphUnitOfWork, storage: WritableStorage, data: bytes) -> str:
  pointer = await storage.create_content(data, graph.storage)
  if isinstance(storage, ExternalWritableStorage):

    async def discard() -> None:
      await storage.discard_unused(pointer)

    graph.storage.cleanup_on_abort(discard)
  return pointer


async def store_file(
  graph: GraphUnitOfWork,
  data: bytes,
  filename: str,
  media_type: str | None = None,
  *,
  origin: str | None = None,
) -> BlockModel:
  target = await StorageManager.resolve_write_target(
    await _destination(graph), graph.storage
  )
  pointer = await _write(graph, target, data)
  return await graph.blocks.create(
    _file_form(
      target.storage_id,
      pointer,
      FileMetadata(filename=filename, size=len(data), media_type=media_type, origin=origin),
    )
  )


async def upload_file(
  data: bytes, filename: str, media_type: str
) -> tuple[BlockModel, bool]:
  metadata = json.dumps([filename, media_type, sha256(data).hexdigest()])
  origin = f"core.upload:{sha256(metadata.encode()).hexdigest()}"
  async with graph_uow() as graph:
    await graph.blocks.acquire_transaction_lock(origin)
    for block in await graph.blocks.get_by_file_origin(origin, lock=True):
      if block.resolver != FILE_RESOLVER or block.storage is None:
        continue
      current = block.file_metadata
      if (
        current is None or current.filename != filename or current.media_type != media_type
      ):
        continue
      storage = StorageManager.from_record(await graph.storage.get(block.storage))
      try:
        if isinstance(storage, PostgreSQLBinaryStorage):
          pointer = PostgreSQLBlobPointer.model_validate_json(block.storage_pointer)
          raw = await graph.storage.read_blob(
            pointer.blob_id, max_bytes=len(data), lock=True
          )
        elif isinstance(storage, ExternalWritableStorage):
          raw = await storage.get_raw_content(block.storage_pointer)
        else:
          continue
      except (ValidationError, LookupError):
        continue
      if raw == data:
        return block, True
    return await store_file(graph, data, filename, media_type, origin=origin), False


async def resolve_file(graph: GraphUnitOfWork, block_id: int) -> BlockModel:
  block = await graph.blocks.get(block_id)
  if block is None:
    raise FileError(f"File or attachment block {block_id} not found", reason="missing_file")
  if _is_core_file(block):
    return block
  candidates = {
    link.to_: target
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
    f"Block {block_id} has no linked file. For an attachment, call "
    f'read_blocks with {{"blocks": [{block_id}], "content": "solved"}} '
    "to fetch it, then retry with the returned file block ID.",
    reason="missing_file",
  )


def _is_core_file(block: BlockModel) -> bool:
  return block.storage is not None and block.resolver.startswith("core.")


def _file_form(storage: int, pointer: str, metadata: FileMetadata) -> BlockForm:
  return BlockForm(
    storage=storage,
    resolver=FILE_RESOLVER,
    content=metadata.wrap(pointer),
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
  with operation("file.read"):
    if block.storage == POSTGRESQL_BINARY_STORAGE_ID:
      pointer = PostgreSQLBlobPointer.model_validate_json(block.storage_pointer)
      raw = await graph.storage.read_blob(pointer.blob_id, max_bytes=max_bytes)
    else:
      raw = await block.get_hydrated_content(refresh=refresh)
  if not isinstance(raw, bytes) or len(raw) > max_bytes:
    raise FileError(f"File is unavailable as bytes or exceeds {max_bytes} bytes")
  return raw


def pdf_pages(raw: bytes, password: SecretStr | None = None) -> tuple[str, ...]:
  """Complete PDF text layer for structured imports. Never silently truncate."""
  if len(raw) > MAX_FILE_BYTES or not raw.startswith(b"%PDF-"):
    raise FileError("Expected a PDF within the file size limit")
  try:
    reader = PdfReader(BytesIO(raw))
    if reader.is_encrypted:
      if password is None:
        raise FileError("PDF password is required", reason="password_required")
      if not reader.decrypt(password.get_secret_value()):
        raise FileError("Incorrect PDF password", reason="incorrect_password")
    if not 0 < len(reader.pages) <= 512:
      raise FileError("Expected 1 to 512 PDF pages", reason="file_size")
    pages = []
    remaining = 1_000_000
    for page in reader.pages:
      text = page.extract_text() or ""
      remaining -= len(text)
      if remaining < 0:
        raise FileError("PDF text is too large", reason="file_size")
      pages.append(text)
    return tuple(pages)
  except FileError:
    raise
  except (
    PyPdfError,
    ValueError,
    OSError,
    TypeError,
    KeyError,
    IndexError,
    NotImplementedError,
  ):
    raise FileError("Cannot read PDF text layer", reason="invalid_pdf") from None


@dataclass(frozen=True)
class ZipMember:
  name: str
  data: bytes

  @property
  def metadata(self) -> FileMetadata:
    return FileMetadata(filename=self.name, size=len(self.data))


async def store_members(
  graph: GraphUnitOfWork, members: Sequence[ZipMember]
) -> tuple[BlockModel, ...]:
  if not members:
    return ()
  destination = await _destination(graph)
  if destination == POSTGRESQL_BINARY_STORAGE_ID:
    blobs = await graph.storage.create_blobs([member.data for member in members])
    return await graph.blocks.create_many(
      _file_form(
        destination,
        PostgreSQLBlobPointer(blob_id=blob).model_dump_json(),
        member.metadata,
      )
      for blob, member in zip(blobs, members, strict=True)
    )

  # Resolve the pool serially on the shared SQL session. Only remote I/O
  # runs concurrently, and the original archive order is retained.
  limit = asyncio.Semaphore(4)

  async def upload(target: ExternalWritableStorage, member: ZipMember) -> BlockForm:
    async with limit:
      pointer = await _write(graph, target, member.data)
      return _file_form(target.storage_id, pointer, member.metadata)

  forms: list[BlockForm | asyncio.Task[BlockForm]] = []
  async with asyncio.TaskGroup() as tasks:
    for member in members:
      target = await StorageManager.resolve_write_target(destination, graph.storage)
      if isinstance(target, ExternalWritableStorage):
        forms.append(tasks.create_task(upload(target, member)))
      else:
        pointer = await _write(graph, target, member.data)
        forms.append(_file_form(target.storage_id, pointer, member.metadata))
  return await graph.blocks.create_many(
    item.result() if isinstance(item, asyncio.Task) else item for item in forms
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
