from dataclasses import dataclass

from .inspection import (
  ByteContentFacts,
  detect_media_type,
  inspect_bytes,
  file_text,
)
from .main import Resolver


@dataclass(frozen=True, slots=True)
class FileSolvedContent(ByteContentFacts):
  """The original file as explicitly inspected by the reader."""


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
  get_text = file_text

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    metadata = self._block.file_metadata
    return (metadata.filename if metadata else None) or "file"
