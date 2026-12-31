from dataclasses import dataclass
from collections.abc import Callable, Iterable
import asyncio
import codecs
from io import BytesIO
import re
from typing import Protocol
from zipfile import BadZipFile, ZipFile

import puremagic

from inkcre_core.schemas.info_base.block import MediaModality

from .contracts import (
  ResolverContentError,
  TextProjectionContext,
  UnsupportedResolverCapability,
)
from .main import MEDIA_MODALITIES, Resolver


@dataclass(frozen=True, slots=True)
class ByteContentFacts:
  """Peer-local actual bytes plus common byte-derived facts."""

  content: bytes
  byte_size: int
  detected_media_type: str | None

  def lexical_facts(self, kind: str, *facts: tuple[str, str | float | None]) -> str:
    return format_lexical_facts(kind, (("media type", self.detected_media_type), *facts))

  def media_type(self, family: MediaModality, subtype: str | None) -> str | None:
    return self.detected_media_type or (
      f"{family}/{subtype}" if subtype is not None else None
    )


def detect_media_type(content: bytes) -> str | None:
  """Detect byte signatures, distinguishing Office packages by their ZIP directory."""
  if not content:
    return None
  # Some fragmented MP4s start with two zero bytes. The short Sounder
  # signature wins in puremagic even when ftyp explicitly advertises MP4.
  if content[4:12] == b"ftypiso5":
    end = int.from_bytes(content[:4], "big")
    if (
      20 <= end <= len(content)
      and end % 4 == 0
      and any(content[i : i + 4] in (b"mp41", b"mp42") for i in range(16, end, 4))
    ):
      return "video/mp4"
  try:
    detected = puremagic.from_string(content, mime=True)
  except puremagic.PureError:
    return None
  if not isinstance(detected, str):
    return None
  if detected == "application/zip" or detected.startswith(
    "application/vnd.openxmlformats-officedocument."
  ):
    # ZIP and OOXML share the same leading signature. Inspect only the directory:
    # encrypted member contents and uncompressed sizes are irrelevant here.
    try:
      with ZipFile(BytesIO(content)) as archive:
        names = set(archive.namelist())
    except (BadZipFile, OSError, ValueError):
      return "application/zip"
    if "[Content_Types].xml" in names:
      office_kinds = [
        kind
        for path, kind in (
          ("word/document.xml", "wordprocessingml.document"),
          ("xl/workbook.xml", "spreadsheetml.sheet"),
          ("ppt/presentation.xml", "presentationml.presentation"),
        )
        if path in names
      ]
      if len(office_kinds) == 1:
        return f"application/vnd.openxmlformats-officedocument.{office_kinds[0]}"
    return "application/zip"
  return detected


_UNICODE_BOMS = {
  codecs.BOM_UTF32_LE: "utf-32",
  codecs.BOM_UTF32_BE: "utf-32",
  codecs.BOM_UTF8: "utf-8-sig",
  codecs.BOM_UTF16_LE: "utf-16",
  codecs.BOM_UTF16_BE: "utf-16",
}


def decode_unicode_bytes(content: bytes, resolver_id: str) -> str:
  """Decode a Unicode BOM when present, otherwise require strict UTF-8."""
  encoding = unicode_bytes_encoding(content)
  try:
    return content.decode(encoding, errors="strict")
  except UnicodeError as error:
    raise ResolverContentError(resolver_id, f"invalid {encoding} text") from error


def unicode_bytes_encoding(content: bytes) -> str:
  return next(
    (candidate for bom, candidate in _UNICODE_BOMS.items() if content.startswith(bom)),
    "utf-8",
  )


_HTML_CHARSET_SEARCH_BYTES = 4096
_HTML_CHARSET_PATTERNS = (
  re.compile(rb"<meta\s+[^>]*charset\s*=\s*['\"]?\s*([a-zA-Z0-9._-]+)", re.I),
  re.compile(rb"<meta\s+[^>]*content\s*=\s*['\"][^'\"]*charset=([a-zA-Z0-9._-]+)", re.I),
)


def decode_html_bytes(content: bytes, resolver_id: str) -> str:
  """Decode HTML using a Unicode BOM, bounded meta declaration, or strict UTF-8."""
  if content.startswith(tuple(_UNICODE_BOMS)):
    return decode_unicode_bytes(content, resolver_id)

  prefix = content[:_HTML_CHARSET_SEARCH_BYTES]
  declared_encoding = next(
    (
      match.group(1).decode("ascii")
      for pattern in _HTML_CHARSET_PATTERNS
      if (match := pattern.search(prefix)) is not None
    ),
    "utf-8",
  )
  try:
    encoding = codecs.lookup(declared_encoding).name
  except LookupError as error:
    raise ResolverContentError(
      resolver_id,
      f"unknown declared HTML charset {declared_encoding}",
    ) from error
  try:
    return content.decode(encoding, errors="strict")
  except UnicodeError as error:
    raise ResolverContentError(resolver_id, f"invalid {encoding} HTML") from error


def require_bytes(content: object, resolver_id: str) -> bytes:
  if not isinstance(content, bytes):
    raise ResolverContentError(resolver_id, "byte-oriented content must be storage-backed")
  return content


def inspect_bytes[T](inspect: Callable[[bytes], T]):
  """Adapt a synchronous format inspector to a storage-backed Resolver."""

  async def solve(
    self: Resolver[T, bytes], *, refresh: bool = False, materialize_missing: bool = False
  ) -> T:
    content = require_bytes(await self.get_raw_content(refresh=refresh), self.__rsotype__)
    return await asyncio.to_thread(inspect, content)

  return solve


def decode_text(decode: Callable[[bytes, str], str]):
  async def solve(
    self: Resolver[str, str | bytes],
    *,
    refresh: bool = False,
    materialize_missing: bool = False,
  ) -> str:
    content = await self.get_raw_content(refresh=refresh)
    return content if isinstance(content, str) else decode(content, self.__rsotype__)

  return solve


class _LexicalFacts(Protocol):
  def lexical_text(self) -> str: ...


async def lexical_text[T: _LexicalFacts](
  self: Resolver[T, bytes],
  *,
  context: TextProjectionContext = "default",
  refresh: bool = False,
  materialize_missing: bool = False,
) -> str:
  if context == "default":
    raise UnsupportedResolverCapability(self.__rsotype__, "text")
  solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)
  return solved.lexical_text()


async def file_text[T](
  self: Resolver[T, bytes],
  *,
  context: TextProjectionContext = "default",
  refresh: bool = False,
  materialize_missing: bool = False,
) -> str:
  """Read saved file facts. Use get_faithful_text on media to request extraction."""
  if context == "default":
    raise UnsupportedResolverCapability(self.__rsotype__, "text")
  if materialize_missing and self.materializes_lexical_children:
    raise UnsupportedResolverCapability(
      self.__rsotype__, "extraction via get_text. Use get_faithful_text"
    )
  kind = MEDIA_MODALITIES.get(self.__rsotype__, "file")
  metadata = self._block.file_metadata
  if metadata is None:
    return kind
  return format_lexical_facts(
    kind, (("media type", metadata.media_type), ("bytes", metadata.size))
  )


# A module-level implementation does not inherit the method description for discovery.
lexical_text.__doc__ = Resolver.get_text.__doc__


def format_lexical_facts(
  kind: str,
  facts: Iterable[tuple[str, object | None]],
) -> str:
  """Format bounded Resolver-owned metadata without serializing arbitrary objects."""
  lines = [kind]
  lines.extend(f"{label}: {value}" for label, value in facts if value is not None)
  return "\n".join(lines)
