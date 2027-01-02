from dataclasses import dataclass
from io import BytesIO
import zipfile

from .contracts import (
  ResolverContentError,
  TextProjectionContext,
  UnsupportedResolverCapability,
)
from .inspection import ByteContentFacts, format_lexical_facts, inspect_bytes
from .ofd import OFD_TYPE, ofd_text
from .main import Resolver


@dataclass(frozen=True, slots=True)
class ZIPSolvedContent(ByteContentFacts):
  member_count: int
  total_compressed_bytes: int
  total_uncompressed_bytes: int
  compression_methods: tuple[int, ...]
  encrypted_member_count: int


def _inspect_zip(content: bytes) -> ZIPSolvedContent:
  try:
    with zipfile.ZipFile(BytesIO(content)) as archive:
      members = archive.infolist()
  except (zipfile.BadZipFile, OSError, ValueError) as error:
    raise ResolverContentError("core.zip.v1", "invalid ZIP archive") from error

  return ZIPSolvedContent(
    content=content,
    byte_size=len(content),
    detected_media_type=OFD_TYPE
    if any(m.filename == "OFD.xml" for m in members)
    else "application/zip",
    member_count=len(members),
    total_compressed_bytes=sum(member.compress_size for member in members),
    total_uncompressed_bytes=sum(member.file_size for member in members),
    compression_methods=tuple(sorted({member.compress_type for member in members})),
    encrypted_member_count=sum(bool(member.flag_bits & 0x1) for member in members),
  )


class ZIPResolver(
  Resolver[ZIPSolvedContent, bytes],
  rso_type="core.zip.v1",
):
  _get_solved_content = inspect_bytes(_inspect_zip)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del materialize_missing
    solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    if solved.detected_media_type == OFD_TYPE:
      return await ofd_text(solved.content)
    if context == "default":
      raise UnsupportedResolverCapability(self.__rsotype__, "text")
    return format_lexical_facts(
      "ZIP",
      (
        ("media type", solved.detected_media_type),
        ("members", solved.member_count),
        ("compressed bytes", solved.total_compressed_bytes),
        ("uncompressed bytes", solved.total_uncompressed_bytes),
        ("encrypted members", solved.encrypted_member_count),
      ),
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "ZIP"
