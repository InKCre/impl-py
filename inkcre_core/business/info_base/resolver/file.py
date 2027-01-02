from dataclasses import dataclass
import re
from typing import Annotated

import pydantic

from .contracts import (
  ResolverContentError,
  TextProjectionContext,
  UnsupportedResolverCapability,
)
from .document_text import lexical_document_text
from .inspection import (
  ByteContentFacts,
  decode_unicode_bytes,
  detect_media_type,
  format_lexical_facts,
  inspect_bytes,
  unicode_bytes_encoding,
)
from .ofd import OFD_TYPE, ofd_text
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


class FileTextPage(pydantic.BaseModel):
  text: str
  encoding: str
  total_lines: int
  next_offset: int | None


# The generic file Resolver may hold any binary format. Accept strict Unicode
# and ordinary textual line separators, rather than guessing a legacy encoding.
_NON_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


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
      text, _ = await self._read_plain_text(refresh=refresh, allow_ofd=True)
      return text
    del materialize_missing
    solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    if solved.detected_media_type == OFD_TYPE:
      return await ofd_text(solved.content)
    facts = format_lexical_facts(
      "file",
      (("media type", solved.detected_media_type), ("bytes", solved.byte_size)),
    )

    try:
      body = self._decode_text(solved.content)
    except UnsupportedResolverCapability:
      return facts
    body = await lexical_document_text(self._block.filename, body)
    return f"{facts}\n{body}" if body else facts

  async def _read_plain_text(
    self, *, refresh: bool = False, allow_ofd: bool = False
  ) -> tuple[str, str]:
    from inkcre_core.business.info_base.files import read_file
    from inkcre_core.persistence.info_base.uow import graph_uow

    if self._block.storage is None:
      raise UnsupportedResolverCapability(self.__rsotype__, "text")
    async with graph_uow() as graph:
      raw = await read_file(graph, self._block, refresh=refresh)
    if allow_ofd and raw.startswith(b"PK") and detect_media_type(raw) == OFD_TYPE:
      return await ofd_text(raw), "utf-8"
    return self._decode_text(raw), unicode_bytes_encoding(raw)

  def _decode_text(self, raw: bytes) -> str:
    try:
      text = decode_unicode_bytes(raw, self.__rsotype__)
    except ResolverContentError:
      raise UnsupportedResolverCapability(self.__rsotype__, "text") from None
    if _NON_TEXT.search(text):
      raise UnsupportedResolverCapability(self.__rsotype__, "text")
    return text

  async def get_text_page(
    self, *, offset: Annotated[int, pydantic.Field(ge=0)] = 0
  ) -> FileTextPage:
    """Read up to 8,000 Unicode characters of a UTF-8 or BOM-encoded file.

    Reports the decoded encoding and total number of lines. Continue with
    next_offset until null.
    """
    text, encoding = await self._read_plain_text()
    end = offset + 8000
    lines = (
      text.count("\n")
      + text.count("\r")
      - text.count("\r\n")
      + int(bool(text) and not text.endswith(("\r", "\n")))
    )
    return FileTextPage(
      text=text[offset:end],
      encoding=encoding,
      total_lines=lines,
      next_offset=end if end < len(text) else None,
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return self._block.filename or "file"
