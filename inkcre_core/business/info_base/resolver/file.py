from dataclasses import dataclass

from .contracts import TextProjectionContext, UnsupportedResolverCapability
from .inspection import (
  ByteContentFacts,
  detect_media_type,
  format_lexical_facts,
  inspect_bytes,
)
from .main import Resolver


@dataclass(frozen=True, slots=True)
class FileSolvedContent(ByteContentFacts):
  pass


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
  media_kind = "file"

  async def read_media(self) -> tuple[str, bytes] | None:
    record = await self.get_solved_content(materialize_missing=False)
    kind = (record.detected_media_type or "").partition("/")[0]
    if kind in ("image", "video", "audio"):
      return kind, record.content
    return None

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    if context == "default":
      raise UnsupportedResolverCapability(self.__rsotype__, "text")
    del materialize_missing
    solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    return format_lexical_facts(
      "file",
      (("media type", solved.detected_media_type), ("bytes", solved.byte_size)),
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    metadata = self._block.file_metadata
    return (metadata.filename if metadata else None) or "file"
