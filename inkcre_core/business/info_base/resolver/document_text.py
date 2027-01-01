"""Index visible document text instead of embedded binary representations."""

import asyncio
import base64
import json
from urllib.parse import unquote
import zlib

from lxml import etree, html


def _lines(value: object) -> str:
  if isinstance(value, str):
    return value
  if isinstance(value, list) and all(isinstance(line, str) for line in value):
    return "".join(value)
  raise ValueError("Invalid notebook text")


def _visible(value: str) -> str:
  if "<" not in value:
    return value
  fragment = html.fragment_fromstring(value, create_parent=True)
  for node in fragment.xpath(".//script | .//style"):
    node.drop_tree()
  return " ".join(fragment.itertext())


def _notebook(text: str) -> str:
  doc = json.loads(text)
  if not isinstance(doc, dict) or doc.get("nbformat") != 4:
    return text
  parts = []
  for cell in doc["cells"]:
    parts.append(_lines(cell["source"]))
    for output in cell.get("outputs", []):
      data = output.get("data", {})
      if "text" in output:
        parts.append(_lines(output["text"]))
      elif "traceback" in output:
        parts.append("\n".join(output["traceback"]))
      elif "text/plain" in data:
        parts.append(_lines(data["text/plain"]))
      elif "text/html" in data:
        parts.append(_visible(_lines(data["text/html"])))
  return "\n".join(parts)


# Bound the aggregate expansion of all pages, including URI escapes, before parsing.
_MAX_INFLATED_BYTES = 64 * 1024 * 1024


def _drawio(text: str) -> str:
  parser = etree.XMLParser(resolve_entities=False, no_network=True)
  root = etree.fromstring(text.encode(), parser)
  if root.tag not in {"mxfile", "mxGraphModel"}:
    return text
  parts = []
  remaining = _MAX_INFLATED_BYTES
  for page in root.iter("diagram") if root.tag == "mxfile" else [root]:
    if name := page.get("name"):
      parts.append(name)
    model = page
    if page.tag == "diagram" and not len(page) and (page.text or "").strip():
      decoder = zlib.decompressobj(-zlib.MAX_WBITS)
      data = decoder.decompress(base64.b64decode(page.text or ""), remaining + 1)
      remaining -= len(data)
      if remaining < 0 or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid or oversized diagram")
      model = etree.fromstring(unquote(data.decode("ascii")).encode(), parser)
    for node in model.iter("mxCell", "object", "UserObject"):
      if label := node.get("value") or node.get("label"):
        parts.append(_visible(label))
  return "\n".join(parts)


async def lexical_document_text(filename: str | None, text: str) -> str:
  suffix = (filename or "").lower().rpartition(".")[-1]
  extract = {"ipynb": _notebook, "drawio": _drawio}.get(suffix)
  if extract is None:
    return text
  try:
    return await asyncio.to_thread(extract, text)
  except (
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RecursionError,
    etree.Error,
    zlib.error,
  ):
    # A filename alone does not guarantee the format. Retain ordinary text search.
    return text
