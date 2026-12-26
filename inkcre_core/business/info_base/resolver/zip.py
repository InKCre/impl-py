from dataclasses import dataclass
from io import BytesIO
import zipfile

from .contracts import ResolverContentError
from .inspection import ByteContentFacts, format_lexical_facts, inspect_bytes, lexical_text
from .main import Resolver


@dataclass(frozen=True, slots=True)
class ZIPSolvedContent(ByteContentFacts):
  member_count: int
  total_compressed_bytes: int
  total_uncompressed_bytes: int
  compression_methods: tuple[int, ...]
  encrypted_member_count: int

  def lexical_text(self) -> str:
    return format_lexical_facts(
      "ZIP",
      (
        ("media type", self.detected_media_type),
        ("members", self.member_count),
        ("compressed bytes", self.total_compressed_bytes),
        ("uncompressed bytes", self.total_uncompressed_bytes),
        ("encrypted members", self.encrypted_member_count),
      ),
    )


def _inspect_zip(content: bytes) -> ZIPSolvedContent:
  try:
    with zipfile.ZipFile(BytesIO(content)) as archive:
      members = archive.infolist()
  except (zipfile.BadZipFile, OSError, ValueError) as error:
    raise ResolverContentError("core.zip.v1", "invalid ZIP archive") from error

  return ZIPSolvedContent(
    content=content,
    byte_size=len(content),
    detected_media_type="application/zip",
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
  get_text = lexical_text

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "ZIP"
