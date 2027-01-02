"""OFD page text only. Do not follow external references or infer signature validity."""

import asyncio
from io import BytesIO
import posixpath
import zipfile
from lxml import etree

from .contracts import ResolverContentError, TextProjectionContext
from .inspection import ByteContentFacts, inspect_bytes
from .main import Resolver

OFD_TYPE = "application/ofd"
_MAX_XML_BYTES = 16 * 1024 * 1024
_NS = "{http://www.ofdspec.org/2016}"


def _page_text(raw: bytes) -> str:
  with zipfile.ZipFile(BytesIO(raw)) as archive:
    budget = _MAX_XML_BYTES
    names = archive.namelist()
    if len(names) != len(set(names)):
      raise ValueError("duplicate package part")

    def read(parent: str, location: str | None):
      nonlocal budget
      path = (location or "").strip()
      if not path or ":" in path or "\\" in path or ".." in path.split("/"):
        raise ValueError("invalid package path")
      name = posixpath.normpath(posixpath.join(posixpath.dirname(parent), path)).lstrip("/")
      part = archive.getinfo(name)
      budget -= part.file_size
      if budget < 0 or part.flag_bits & 1:
        raise ValueError("oversized or encrypted XML")
      parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
      root = etree.fromstring(archive.read(part), parser=parser)
      if root.getroottree().docinfo.doctype:
        raise ValueError("unexpected DTD")
      return name, root

    _, index = read("", "OFD.xml")
    if index.tag != _NS + "OFD":
      raise ValueError("invalid OFD root")
    pages = []
    for body in index.findall(_NS + "DocBody"):
      name, document = read("", body.findtext(_NS + "DocRoot"))
      refs = document.findall(f"{_NS}Pages/{_NS}Page")
      if document.tag != _NS + "Document" or not refs or len(pages) + len(refs) > 512:
        raise ValueError("invalid page directory")
      for ref in refs:
        _, page = read(name, ref.get("BaseLoc"))
        if page.tag != _NS + "Page":
          raise ValueError("invalid page")
        pages.append(
          "\n".join(node.text for node in page.iter(_NS + "TextCode") if node.text)
        )
    if not pages:
      raise ValueError("missing document")
    return "\n".join(pages)


async def ofd_text(raw: bytes) -> str:
  try:
    return await asyncio.to_thread(_page_text, raw)
  except (
    KeyError,
    ValueError,
    RuntimeError,
    OSError,
    zipfile.BadZipFile,
    etree.XMLSyntaxError,
  ) as error:
    raise ResolverContentError(
      "core.ofd.v1", "invalid or unsupported OFD package"
    ) from error


def _inspect_ofd(raw: bytes) -> ByteContentFacts:
  return ByteContentFacts(content=raw, byte_size=len(raw), detected_media_type=OFD_TYPE)


class OFDResolver(Resolver[ByteContentFacts, bytes], rso_type="core.ofd.v1"):
  _get_solved_content = inspect_bytes(_inspect_ofd)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    raw = await self.get_raw_content(refresh=refresh)
    return await ofd_text(raw)

  async def get_label(self, *, refresh: bool = False) -> str:
    return "OFD"
