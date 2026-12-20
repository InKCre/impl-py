"""Discover editorial links from existing newsletter body alternatives."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from html import unescape
from unicodedata import normalize
from urllib.parse import unquote, unquote_plus, urlsplit

from bs4 import BeautifulSoup, Tag

from .newsletter import clean_link, clean_newsletter_html


@dataclass(frozen=True)
class Recommendation:
  title: str
  url: str
  section: str | None
  note: str | None


@dataclass(frozen=True)
class _Entry:
  title: str
  url: str
  section: str | None
  note: str | None
  excluded: bool


_HTML_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_MD_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_MD_LIST_ITEM = re.compile(r" {0,3}(?:[-+*]|\d+[.)])\s+(.+)")
_MD_LINK = re.compile(
  r"\[((?:[^\[\]\\]|\\.|\[[^\[\]]*\])+)\]\("
  r"\s*(?:<([^<>\s]+)>|((?:[^\s()<>]|\([^()\s]*\))+))"
  r"""(?:\s+["'][^"']*["'])?\s*\)"""
)
_INLINE_NOTE = re.compile(r"(?:\s+[–—-]\s+|:\s+)(.+)")
_PLAIN_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_CONTROL_LABEL = re.compile(
  r"(?:unsubscribe|manage (?:your )?(?:email )?(?:preferences|subscriptions?)|"
  r"(?:update )?(?:email|subscription) preferences|read (?:more|online)|"
  r"view (?:this (?:email|issue|message) )?(?:online|in (?:your )?browser)|"
  r"share(?: (?:this|on .+|via .+))?|forward (?:this (?:email|issue)|to a friend)|"
  r"subscribe(?: now)?|click here|learn more|buy now|shop now|"
  r"privacy policy|terms of service|"
  r"退订|取消订阅|管理订阅(?:偏好)?|在浏览器中(?:查看|阅读)|分享|订阅|了解更多)",
  re.IGNORECASE,
)
_PROMOTIONAL = re.compile(
  r"(?:ads?|advertisements?|advertorials?|sponsors?(?:hip)?|sponsored(?: content)?|"
  r"paid (?:promotion|partnership)|promoted|partner content|(?:from )?our sponsors?|"
  r"广告|廣告|赞助|贊助|推广|推廣)",
  re.IGNORECASE,
)
_PROMOTIONAL_PREFIX = re.compile(
  rf"^(?:\[{_PROMOTIONAL.pattern}\]|【{_PROMOTIONAL.pattern}】|"
  rf"{_PROMOTIONAL.pattern}\s*[:：—–-]|(?:sponsored by|presented by|brought to you by)\s+)",
  re.IGNORECASE,
)
_CONTROL_PATH = re.compile(
  r"^(?:unsubscribe|opt[-_]?out|subscribe|preferences|manage[-_]subscription|"
  r"share|sharer(?:\.php)?|sharing|intent|forward|view[-_](?:email|online|in[-_]browser)|"
  r"clicks?|trk|track(?:ing)?|redirect|ads?|affiliate|auth|oauth|"
  r"login|logout|reset[-_]password|magic[-_]link|token)(?:/|$)",
  re.IGNORECASE,
)
_SENSITIVE_PARAMETER = re.compile(
  r"(?:.*[-_])?(?:token|signature|credential|password|secret|session(?:[-_]?id)?|"
  r"email(?:[-_]?(?:address|hash))?)|sig|auth|(?:x[-_])?api[-_]?key|jwt|access[-_]?key|"
  r"(?:access|auth|refresh|security|session|reset)token|subscriber(?:[-_]?id)?|"
  r"recipient(?:[-_]?id)?|x-amz-.*|x-goog-.*",
  re.IGNORECASE,
)
_SHORTENERS = {
  "bit.ly",
  "t.co",
  "lnkd.in",
  "tinyurl.com",
  "buff.ly",
  "ow.ly",
  "shorturl.at",
}


def _space(value: str) -> str:
  return " ".join(value.split())


def _key(value: str) -> str:
  return _space(normalize("NFKC", value)).casefold()


def _excluded_label(label: str) -> bool:
  return bool(
    _CONTROL_LABEL.fullmatch(label.rstrip("!。."))
    or _PROMOTIONAL.fullmatch(label)
    or _PROMOTIONAL_PREFIX.match(label)
  )


def _direct_url(value: str) -> str | None:
  if re.search(r"[\s\\\x00-\x1f\x7f]", value):
    return None
  try:
    url = urlsplit(value)
    host = (url.hostname or "").rstrip(".")
    url.port  # Reject malformed or out-of-range ports.
  except ValueError:
    return None
  if (
    url.scheme not in {"http", "https"}
    or not host
    or "%" in host
    or url.username is not None
  ):
    return None

  path = unquote(url.path).lstrip("/")
  if (
    host.removeprefix("www.") in _SHORTENERS
    or host.partition(".")[0]
    in {"ad", "ads", "click", "clicks", "trk", "track", "tracking", "redirect"}
    or _CONTROL_PATH.match(path)
    or re.search(r"(?:^|/)[\w.~=-]{96,}(?:/|$)", path)
  ):
    return None

  for parameter in re.split(r"[&;?#]", f"{url.query}&{url.fragment}"):
    name, _, raw_value = parameter.partition("=")
    key = unquote_plus(name).lower()
    if _SENSITIVE_PARAMETER.fullmatch(key):
      return None
    if key in {
      "url",
      "u",
      "target",
      "to",
      "next",
      "dest",
      "destination",
      "redirect",
      "redirect_uri",
    }:
      if unquote_plus(raw_value).lower().startswith(("/", "http:", "https:")):
        return None
  return clean_link(value)


def _url_identity(value: str) -> tuple[str, str, str, str, str]:
  url = urlsplit(value)
  return url.scheme, url.netloc.lower(), url.path or "/", url.query, url.fragment


def _html_excluded(element: Tag) -> bool:
  for tag in (element, *element.parents):
    if tag.name in {"aside", "footer", "nav", "pre"} or tag.get("role") in {
      "complementary",
      "contentinfo",
      "navigation",
    }:
      return True
    labels = [*tag.get_attribute_list("class"), tag.get("id")]
    if any(
      _PROMOTIONAL.fullmatch(word)
      for label in labels
      if isinstance(label, str)
      for word in re.split(r"[-_]", label)
    ):
      return True
  return False


def _note(value: str) -> str | None:
  value = _space(_PLAIN_URL.sub("", value)).strip()
  return value if value and not _excluded_label(value) else None


def _next_content_sibling(element: Tag) -> Tag | None:
  sibling = element.find_next_sibling()
  while sibling and not (
    sibling.get_text(strip=True) or sibling.name == "hr" or sibling.find(["a", "hr"])
  ):
    sibling = sibling.find_next_sibling()
  return sibling


def _html_note(heading: Tag) -> str | None:
  element = heading.find_parent("a") or heading
  paragraph = _next_content_sibling(element)
  if paragraph is None and (row := heading.find_parent("tr")) is not None:
    next_row = _next_content_sibling(row)
    if next_row and next_row.name == "tr":
      paragraph = next_row.find([*_HTML_HEADINGS, "p", "li", "hr"])
  if paragraph and paragraph.name == "p" and not _html_excluded(paragraph):
    return _note(paragraph.get_text())
  return None


def _html_entries(source: str) -> list[_Entry]:
  soup = BeautifulSoup(clean_newsletter_html(source), "html.parser")
  entries = []
  section = None
  for block in soup.find_all([*_HTML_HEADINGS, "li"]):
    heading = block.name in _HTML_HEADINGS
    title_block = _space(block.get_text())
    if not title_block:
      continue
    excluded = _html_excluded(block)
    links = block.find_all("a", href=True)
    if heading and not links:
      enclosing_link = block.find_parent("a", href=True)
      if enclosing_link is None:
        if not excluded:
          section = title_block
        continue
      links = [enclosing_link]
    if len(links) != 1:
      continue
    link = links[0]
    title = _space(link.get_text())
    if not title or not title_block.startswith(title):
      continue
    suffix = title_block[len(title) :]
    inline = _INLINE_NOTE.fullmatch(suffix) if not heading else None
    if suffix and inline is None:
      continue
    note = _note(inline[1]) if inline else _html_note(block) if heading else None
    entries.append(_Entry(title, str(link["href"]), section, note, excluded))
  return entries


def _markdown_label(value: str) -> str:
  value = re.sub(r"(\*\*|__|\x60)(\S.*?\S|\S)\1", r"\2", value)
  value = re.sub(r"\\([!-/:-@\[-\x60{-~])", r"\1", value)
  return _space(unescape(value))


def _markdown_note(lines: list[str], start: int) -> str | None:
  parts = []
  for index in range(start, len(lines)):
    line = lines[index].strip()
    if not line:
      if parts:
        break
      continue
    if line.startswith(("#", ">", "\x60\x60\x60", "~~~", "---")) or _MD_LIST_ITEM.match(
      line
    ):
      break
    parts.append(_MD_LINK.sub(r"\1", line))
  return _note(_markdown_label(" ".join(parts)))


def _text_entries(source: str) -> list[_Entry]:
  entries = []
  section = None
  fence = None
  lines = source.splitlines()
  for index, line in enumerate(lines):
    marker = re.match(r" {0,3}(\x60{3,}|~{3,})", line)
    if marker:
      if fence is None:
        fence = marker[1]
      elif marker[1].startswith(fence) and not line[marker.end() :].strip():
        fence = None
      continue
    if fence is not None:
      continue
    heading = _MD_HEADING.fullmatch(line)
    item = heading or _MD_LIST_ITEM.fullmatch(line)
    if item is None:
      continue
    content = item[1].strip()
    if len(content) > 4 and content[:2] in {"**", "__"} and content.endswith(content[:2]):
      content = content[2:-2].strip()
    link = _MD_LINK.match(content)
    if link is None:
      if heading and not content.startswith("["):
        section = _space(_PLAIN_URL.sub("", _markdown_label(_MD_LINK.sub(r"\1", content))))
      continue
    suffix = content[link.end() :]
    inline = _INLINE_NOTE.fullmatch(suffix) if not heading else None
    if suffix and inline is None:
      continue
    title = _markdown_label(link[1])
    note = _note(_markdown_label(inline[1])) if inline else None
    if heading:
      note = _markdown_note(lines, index + 1)
    entries.append(_Entry(title, unescape(link[2] or link[3]), section, note, False))
  return entries


def discover_recommendations(*, html: str | None, text: str | None) -> list[Recommendation]:
  """Return title links with a direct destination and nearby editorial context."""
  grouped: dict[str, list[_Entry]] = defaultdict(list)
  # The plain-text alternative often carries direct links and their reading order.
  entries = [*_text_entries(text or ""), *_html_entries(html or "")]
  for entry in entries:
    if entry.title:
      grouped[_key(entry.title)].append(entry)

  recommendations = []
  seen_urls = set()
  for matches in grouped.values():
    if any(
      entry.excluded or _excluded_label(entry.title) or _excluded_label(entry.section or "")
      for entry in matches
    ):
      continue
    urls = {}
    for entry in matches:
      if (url := _direct_url(entry.url)) is not None:
        urls.setdefault(_url_identity(url), url)
    if len(urls) != 1:
      continue
    ((identity, url),) = urls.items()
    if identity in seen_urls:
      continue
    seen_urls.add(identity)
    section = next((entry.section for entry in matches if entry.section), None)
    note = next((entry.note for entry in matches if entry.note), None)
    recommendations.append(Recommendation(matches[0].title, url, section, note))
  return recommendations
