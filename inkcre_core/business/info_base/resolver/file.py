from dataclasses import dataclass

from .inspection import (
  ByteContentFacts,
  detect_media_type,
  format_lexical_facts,
  inspect_bytes,
  lexical_text,
)
from .main import Resolver


@dataclass(frozen=True, slots=True)
class FileSolvedContent(ByteContentFacts):
  def lexical_text(self) -> str:
    return format_lexical_facts(
      "file",
      (("media type", self.detected_media_type), ("bytes", self.byte_size)),
    )


def _inspect_file(content: bytes) -> FileSolvedContent:
  return FileSolvedContent(
    content=content,
    byte_size=len(content),
    detected_media_type=detect_media_type(content),
  )


class FileResolver(
  Resolver[FileSolvedContent, bytes],
  rso_type="core.file.v1",
):
  _get_solved_content = inspect_bytes(_inspect_file)
  get_text = lexical_text

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    metadata = self._block.file_metadata
    return (metadata.filename if metadata else None) or "file"
