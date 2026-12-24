"""Transactional Core file storage and bounded ZIP reading."""

from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
import ntpath
import stat
from struct import unpack_from
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from uuid import UUID

from inkcre_core.business.info_base.storage.postgresql import PostgreSQLBlobPointer
from inkcre_core.business.source.config import POSTGRESQL_BINARY_STORAGE_ID
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata

FILE_RESOLVER = "core.file.v1"
ZIP_MEMBER = "core.zip.member"
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_ZIP_MEMBERS = 128
MAX_ZIP_BYTES = 32 * 1024 * 1024


class FileError(ValueError):
  pass


async def store_file(
  graph: GraphUnitOfWork, data: bytes, filename: str, media_type: str | None = None
) -> BlockModel:
  return await graph.blocks.create(
    _file_form(await graph.storage.create_blob(data), len(data), filename, media_type)
  )


def _file_form(
  blob: UUID, size: int, filename: str, media_type: str | None = None
) -> BlockForm:
  pointer = PostgreSQLBlobPointer(blob_id=blob)
  metadata = FileMetadata(filename=filename, size=size, media_type=media_type)
  return BlockForm(
    storage=POSTGRESQL_BINARY_STORAGE_ID,
    resolver=FILE_RESOLVER,
    content=metadata.wrap(pointer.model_dump_json()),
  )


async def read_file(
  graph: GraphUnitOfWork, block: BlockModel, *, max_bytes: int = MAX_FILE_BYTES
) -> bytes:
  if block.storage is None or not block.resolver.startswith("core."):
    raise FileError("Expected a storage-backed Core file block")
  metadata = block.file_metadata
  if metadata and metadata.size is not None and metadata.size > max_bytes:
    raise FileError(f"File exceeds {max_bytes} bytes")
  if block.storage == POSTGRESQL_BINARY_STORAGE_ID:
    pointer = PostgreSQLBlobPointer.model_validate_json(block.storage_pointer)
    raw = await graph.storage.read_blob(pointer.blob_id, max_bytes=max_bytes)
  else:
    raw = await block.get_hydrated_content()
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
    raise FileError("Invalid or damaged ZIP")
  disk, first_disk, on_disk, count, directory_bytes = unpack_from("<HHHHI", raw, end + 4)
  if end >= 20 and raw[end - 20 : end - 16] == b"PK\x06\x07":
    raise FileError("ZIP64 central directories are unsupported")
  if disk or first_disk or on_disk != count:
    raise FileError("Multi-volume ZIP is unsupported")
  if count > MAX_ZIP_MEMBERS:
    raise FileError("ZIP exceeds 128 members")
  if directory_bytes > 512 * 1024:
    raise FileError("ZIP directory exceeds 512 KiB")


def _check_zip_limits(entries) -> None:
  if len(entries) > MAX_ZIP_MEMBERS:
    raise FileError("ZIP exceeds 128 members")
  if any(entry.file_size > MAX_FILE_BYTES for entry in entries):
    raise FileError("A ZIP member exceeds 16 MiB")
  if sum(entry.file_size for entry in entries) > MAX_ZIP_BYTES:
    raise FileError("ZIP expands beyond 32 MiB")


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
          raise FileError("ZIP password is required")
        try:
          with archive.open(entry, pwd=password) as stream:
            limit = min(MAX_FILE_BYTES, MAX_ZIP_BYTES - total)
            data = stream.read(limit + 1)
        except RuntimeError:
          if encrypted:
            raise FileError("Incorrect ZIP password") from None
          raise
        if len(data) > limit or len(data) != entry.file_size:
          raise FileError("ZIP member has an invalid expanded size")
        result.append(ZipMember(_member_name(entry), data))
        total += len(data)
      if not result:
        raise FileError("ZIP has no files")
      return result
  except (AESBadZipFile, BadZipFile, EOFError, RuntimeError, NotImplementedError, OSError):
    raise FileError("Invalid or damaged ZIP") from None
