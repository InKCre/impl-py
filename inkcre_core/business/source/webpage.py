"""Read a selected public webpage as text for collection by a Source."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import re
import socket
import ssl

import aiohttp
from aiohappyeyeballs import AddrInfoType
import certifi
import html2text
from lxml import etree, html
from readability import Document
from readability.readability import Unparseable
from yarl import URL

from inkcre_core.business.info_base.resolver.contracts import ResolverContentError
from inkcre_core.business.info_base.resolver.inspection import (
  decode_html_bytes,
  decode_unicode_bytes,
)
from inkcre_core.business.info_base.storage.http import (
  StorageContentTooLargeError,
  read_response_bytes,
)

__all__ = ["Webpage", "WebpageError", "fetch_webpage"]

_TIMEOUT_SECONDS = 15
_MAX_REDIRECTS = 5
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}
_HTML_TYPES = {"text/html", "application/xhtml+xml"}
_TEXT_TYPES = {"text/plain", "text/markdown", "text/x-markdown"}
_GLOBAL_IPV6_UNICAST = ipaddress.ip_network("2000::/3")
_MARKDOWN_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?$", re.M | re.S)
_FRONTMATTER_TITLE = re.compile(r"^title:[ \t]*(.+)$", re.M)
_STREAMED_HTML = re.compile(r'\$RC\("(B:[0-9a-f]+)","(S:[0-9a-f]+)"\)')
_BAD_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_GATE_TITLES = {
  "access denied",
  "attention required",
  "authentication required",
  "enable javascript",
  "forbidden",
  "just a moment",
  "log in",
  "not found",
  "page not found",
  "request blocked",
  "robot check",
  "sign in",
  "unauthorized",
  "verify you are human",
  "vercel security checkpoint",
}
_CHROME = (
  "//nav | //aside | //footer | //body/header | //script | //style | //template | "
  "//noscript | //form | //dialog | //iframe | //svg | //canvas | //video | //audio | "
  "//*[@hidden or @aria-hidden='true' or @role='navigation']"
)
_MARKDOWN_BODY = "contains(concat(' ', normalize-space(@class), ' '), ' markdown-body ')"
_README = (
  "(//*[@id='readme']//article | "
  f"//*[{_MARKDOWN_BODY} and (self::article or ancestor::*[@id='readme'])])[1]"
)
_BODY_TEXT = (
  ".//text()[not(ancestor::a or ancestor::h1 or ancestor::h2 or ancestor::h3 or "
  "ancestor::h4 or ancestor::h5 or ancestor::h6 or ancestor::header)]"
)


@dataclass(frozen=True, slots=True)
class Webpage:
  url: str
  title: str
  text: str


class WebpageError(ValueError):
  """An expected fetch failure with a URL-free machine reason."""

  def __init__(self, reason: str):
    self.reason = reason
    super().__init__(reason)


def _checked_url(value: str | URL) -> URL:
  try:
    url = URL(value)
    invalid = (
      url.scheme not in {"http", "https"}
      or not url.raw_host
      or url.raw_user is not None
      or url.raw_password is not None
      or url.port == 0
    )
  except ValueError:
    raise WebpageError("invalid_url") from None
  if invalid:
    raise WebpageError("invalid_url")
  return url.with_fragment(None)


def _public_socket(info: AddrInfoType) -> socket.socket:
  # Inspect the exact address passed to connect(), after DNS and on every hop.
  family, kind, protocol, _, destination = info
  if family not in {socket.AF_INET, socket.AF_INET6}:
    raise WebpageError("non_public_address")
  try:
    ip = ipaddress.ip_address(destination[0])
  except ValueError:
    raise WebpageError("non_public_address") from None
  if isinstance(ip, ipaddress.IPv6Address):
    if ip.scope_id or (len(destination) == 4 and destination[3]):
      raise WebpageError("non_public_address")
    if ip.ipv4_mapped is not None:
      ip = ip.ipv4_mapped
    elif ip not in _GLOBAL_IPV6_UNICAST:
      raise WebpageError("non_public_address")
  if not ip.is_global or ip.is_multicast or ip.is_reserved:
    raise WebpageError("non_public_address")
  return socket.socket(family, kind, protocol)


def _decode(data: bytes, media_type: str, charset: str | None) -> str:
  try:
    if charset:
      source = data.decode(charset)
    elif media_type in _HTML_TYPES:
      source = decode_html_bytes(data, "webpage")
    else:
      source = decode_unicode_bytes(data, "webpage")
  except (LookupError, UnicodeError, ResolverContentError):
    raise WebpageError("no_readable_content") from None
  if _BAD_CONTROLS.search(source):
    raise WebpageError("no_readable_content")
  return source.lstrip("\ufeff")


def _plain_page(url: URL, source: str) -> Webpage:
  text = source.strip()
  frontmatter_title = ""
  if metadata := _MARKDOWN_FRONTMATTER.match(text[:8192]):
    if field := _FRONTMATTER_TITLE.search(metadata[1]):
      frontmatter_title = field[1].strip()
      if len(frontmatter_title) > 1 and (
        frontmatter_title[0] == frontmatter_title[-1] in {"'", '"'}
      ):
        frontmatter_title = frontmatter_title[1:-1]
    text = text[metadata.end() :].strip()
  first, _, rest = text.partition("\n")
  heading = re.fullmatch(r"#{1,6}\s+(.+?)(?:\s+#+)?", first.rstrip())
  if heading:
    title, evidence = heading[1], rest
  else:
    title, evidence = first if rest.strip() else url.name or url.host or "", text
  if not evidence.strip() or re.fullmatch(
    r"(?:\d{3}:?\s*)?(?:not found|forbidden|access denied|unauthorized)\s*[.!]?",
    evidence.strip(),
    re.I,
  ):
    raise WebpageError("no_readable_content")
  return Webpage(str(url), " ".join((frontmatter_title or title).split())[:240], text)


def _is_gate_title(title: str) -> bool:
  label = re.split(r"\s+[|–—-]\s+", title, maxsplit=1)[0]
  return label.rstrip(" .!…").casefold() in _GATE_TITLES


def _reveal_streamed_html(document: html.HtmlElement) -> None:
  # React streams completed server-rendered HTML in hidden containers alongside
  # matching Suspense placeholders and completion markers. Read only those
  # containers as HTML, without evaluating the surrounding script.
  placeholders = set(
    document.xpath(
      "//template[preceding-sibling::node()[1][self::comment() and .='$?']]/@id"
    )
  )
  if not placeholders:
    return
  completed = {
    segment_id
    for script in document.xpath("//script[not(@src)]/text()")
    for placeholder_id, segment_id in _STREAMED_HTML.findall(script)
    if placeholder_id in placeholders
  }
  for fragment in document.xpath("//div[@hidden and @id]"):
    if fragment.get("id") in completed:
      del fragment.attrib["hidden"]


def _html_page(url: URL, source: str) -> Webpage:
  try:
    document = html.document_fromstring(source)
    title = " ".join(document.xpath("string(//title[1])").split())
    if _is_gate_title(title) or document.xpath(
      "//meta[translate(@http-equiv, 'REFSH', 'refsh')='refresh']"
    ):
      raise WebpageError("no_readable_content")

    _reveal_streamed_html(document)
    for element in document.xpath(_CHROME):
      if element is document:
        raise WebpageError("no_readable_content")
      element.drop_tree()

    main = document.xpath("//main | //*[@role='main']")
    # Preserve the opening document separately from subsequent discussion blocks.
    markdown = main[0].xpath(f"(.//*[{_MARKDOWN_BODY}])[1]") if len(main) == 1 else []
    if (url.host or "").rstrip(".") in {"github.com", "www.github.com"}:
      candidates = document.xpath(_README) or markdown
      if not candidates:
        raise WebpageError("no_readable_content")
      body = candidates[0]
    else:
      articles = document.xpath("//article[not(ancestor::article)]")
      if len(articles) == 1:
        body = articles[0]
      elif markdown:
        body = markdown[0]
      elif len(main) == 1:
        body = main[0]
      else:
        cleaned = html.tostring(document, encoding="unicode")
        body = html.fromstring(Document(cleaned).summary(html_partial=True))

    heading = " ".join(body.xpath("string(.//h1[1])").split())
    evidence = " ".join(" ".join(body.xpath(_BODY_TEXT)).split())
    if (
      _is_gate_title(heading)
      or sum(character.isalnum() for character in evidence) < 24
      or evidence.casefold() in {title.casefold(), heading.casefold()}
    ):
      raise WebpageError("no_readable_content")
    title = title or heading

    renderer = html2text.HTML2Text(bodywidth=0)
    renderer.ignore_images = True
    renderer.ignore_links = True
    text = renderer.handle(html.tostring(body, encoding="unicode")).strip()
    if not text:
      raise WebpageError("no_readable_content")
  except (etree.ParserError, Unparseable):
    raise WebpageError("no_readable_content") from None
  return Webpage(str(url), " ".join(title.split())[:240] or url.host or "", text)


async def fetch_webpage(url: str) -> Webpage:
  """Fetch a public HTTP(S) text document without cookies or proxy settings."""
  current = _checked_url(url)
  try:
    async with asyncio.timeout(_TIMEOUT_SECONDS):
      connector = aiohttp.TCPConnector(
        ssl=ssl.create_default_context(cafile=certifi.where()),
        socket_factory=_public_socket,
        happy_eyeballs_delay=None,
      )
      async with aiohttp.ClientSession(
        connector=connector,
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
        auto_decompress=False,
        headers={
          "Accept": "text/html, application/xhtml+xml, text/markdown, text/plain",
          "Accept-Encoding": "identity",
        },
      ) as session:
        for redirects in range(_MAX_REDIRECTS + 1):
          async with session.get(current, allow_redirects=False) as response:
            if response.status in _REDIRECTS and (
              location := response.headers.get("Location")
            ):
              if redirects == _MAX_REDIRECTS:
                raise WebpageError("redirect_limit")
              try:
                destination = current.join(URL(location))
              except ValueError:
                raise WebpageError("invalid_url") from None
              current = _checked_url(destination)
              continue
            if response.status != 200:
              raise WebpageError(f"http_{response.status}")
            if response.content_type not in _HTML_TYPES | _TEXT_TYPES:
              raise WebpageError("unsupported_media_type")
            if response.headers.get("Content-Encoding", "identity").strip().casefold() != (
              "identity"
            ):
              raise WebpageError("unsupported_content_encoding")
            data = await read_response_bytes(response, _MAX_RESPONSE_BYTES)
            parser = _html_page if response.content_type in _HTML_TYPES else _plain_page
            source = _decode(data, response.content_type, response.charset)
            return await asyncio.to_thread(parser, current, source)
  except TimeoutError:
    raise WebpageError("timeout") from None
  except StorageContentTooLargeError:
    raise WebpageError("response_too_large") from None
  except (aiohttp.ClientError, OSError):
    raise WebpageError("network_error") from None
  raise WebpageError("redirect_limit")
