"""Discover direct links and their uses in archived publication bodies."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from functools import cache
from html import unescape
from unicodedata import normalize
from urllib.parse import unquote, unquote_plus, urlsplit

from bs4 import BeautifulSoup, Tag

from .newsletter import clean_link, clean_newsletter_html


@dataclass(frozen=True)
class Reference:
  title: str
  url: str
  section: str | None
  note: str | None
  role: str = "recommendation"
  kind: str = "web"


@dataclass(frozen=True)
class _Entry:
  title: str
  url: str
  section: str | None
  note: str | None
  excluded: bool
  role: str = "recommendation"


_HTML_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_MD_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_MD_LIST_ITEM = re.compile(r" {0,3}(?:[-+*]|\d+[.)])\s+(.+)")
_MD_LINK = re.compile(
  r"\[((?:[^\[\]\\]|\\.|\[[^\[\]]*\])+)\]\("
  r"\s*(?:<([^<>\s]+)>|((?:[^\s()<>]|\([^()\s]*\))+))"
  r"""(?:\s+["'][^"']*["'])?\s*\)"""
)
_INLINE_NOTE = re.compile(r"(?:\s+[–—-]\s+|:\s+)(.+)")
_PLAIN_URL = re.compile(r"""https?://[^\s<>\[\]"']+""", re.IGNORECASE)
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
  r"clicks?|cl[0-9]+|trk|track(?:ing)?|redirect|ads?|affiliate|auth|oauth|"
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


def _promotional(label: str) -> bool:
  return bool(_PROMOTIONAL.fullmatch(label) or _PROMOTIONAL_PREFIX.match(label))


def _excluded_label(label: str) -> bool:
  return bool(_CONTROL_LABEL.fullmatch(label.rstrip("!。."))) or _promotional(label)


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
    or bool(re.search(r"/(?:comment|poll)/(?:share|vote)(?:/|$)", "/" + path))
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
    } and unquote_plus(raw_value).lower().startswith(("/", "http:", "https:")):
      return None
  return clean_link(value)


type _Destination = tuple[str, str, str, str, str]


def _url_identity(value: str) -> _Destination:
  url = urlsplit(value)
  return url.scheme, url.netloc.lower(), url.path or "/", url.query, url.fragment


def _html_control(element: Tag) -> bool:
  return any(
    tag.name in {"footer", "nav", "pre", "code"}
    or tag.get("role") in {"contentinfo", "navigation"}
    for tag in (element, *element.parents)
  )


def _html_promotion(element: Tag) -> bool:
  return any(
    _PROMOTIONAL.fullmatch(word)
    for tag in (element, *element.parents)
    for label in (*tag.get_attribute_list("class"), tag.get("id"))
    if isinstance(label, str)
    for word in re.split(r"[-_]", label)
  )


def _note(value: str) -> str | None:
  value = _space(_PLAIN_URL.sub("", value))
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
  if paragraph and paragraph.name == "p" and not _html_control(paragraph):
    return _note(paragraph.get_text())
  return None


def _html_entries(source: str) -> list[_Entry]:
  soup = BeautifulSoup(clean_newsletter_html(source), "html.parser")
  entries = []
  section = None
  blocks = (*_HTML_HEADINGS, "li", "p", "div", "td")
  for element in soup.find_all([*_HTML_HEADINGS, "a"]):
    if element.name in _HTML_HEADINGS:
      if not element.find("a", href=True) and not element.find_parent("a", href=True):
        if not _html_control(element) and not _html_promotion(element):
          section = _space(element.get_text(" ", strip=True)) or section
      continue
    if not element.has_attr("href"):
      continue
    block = element.find(_HTML_HEADINGS) or element.find_parent(blocks) or element
    heading = block.name in _HTML_HEADINGS
    title = _space(element.get_text(" ", strip=True))
    if not title:
      continue
    title_block = _space(block.get_text())
    suffix = title_block[len(title) :] if title_block.startswith(title) else ""
    inline = _INLINE_NOTE.fullmatch(suffix) if block.name == "li" else None
    structured = (
      (heading or block.name == "li")
      and title_block.startswith(title)
      and (not suffix or inline is not None)
      and len(block.find_all("a", href=True)) <= 1
    )
    if structured:
      note = _note(inline[1]) if inline else _html_note(block) if heading else None
    else:
      note = _note(title_block)
    role = (
      "promotion"
      if _html_promotion(element)
      else ("recommendation" if structured else "inline")
    )
    entries.append(
      _Entry(title, str(element["href"]), section, note, _html_control(element), role)
    )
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


def _bare_link(match: re.Match) -> str:
  url = match[0].rstrip(".,;!。")
  while url.endswith(")") and url.count(")") > url.count("("):
    url = url[:-1]
  return url


def _text_entries(source: str) -> list[_Entry]:
  entries = []
  section = None
  fence = None
  lines = source.splitlines()
  for index, line in enumerate(lines):
    marker = re.match(r" {0,3}(`{3,}|~{3,})", line)
    if marker:
      if fence is None:
        fence = marker[1]
      elif marker[1].startswith(fence) and not line[marker.end() :].strip():
        fence = None
      continue
    if fence is not None or line.lstrip().startswith(">"):
      continue

    heading = _MD_HEADING.fullmatch(line)
    item = heading or _MD_LIST_ITEM.fullmatch(line)
    content = item[1].strip() if item else line.strip()
    if len(content) > 4 and content[:2] in {"**", "__"} and content.endswith(content[:2]):
      content = content[2:-2].strip()
    links = list(_MD_LINK.finditer(content))
    prose = _MD_LINK.sub(r"\1", content)
    if heading and not links and not _PLAIN_URL.search(content):
      section = _markdown_label(content) or section
      continue

    paragraph = _note(_markdown_label(prose).strip(" []()–—-"))
    if paragraph is None and index and lines[index - 1].strip():
      paragraph = _note(_markdown_label(_MD_LINK.sub(r"\1", lines[index - 1])))

    for link in links:
      suffix = content[link.end() :]
      inline = _INLINE_NOTE.fullmatch(suffix) if not heading else None
      structured = bool(
        item and not link.start() and len(links) == 1 and (not suffix or inline is not None)
      )
      note = paragraph
      if structured:
        note = (
          _markdown_note(lines, index + 1)
          if heading
          else (_note(_markdown_label(inline[1])) if inline else None)
        )
      entries.append(
        _Entry(
          _markdown_label(link[1]),
          unescape(link[2] or link[3]),
          section,
          note,
          False,
          "recommendation" if structured else "inline",
        )
      )

    remaining = _MD_LINK.sub("", content)
    for match in _PLAIN_URL.finditer(remaining):
      url = _bare_link(match)
      entries.append(_Entry("", unescape(url), section, paragraph, False, "inline"))
  return entries


_PROMOTION_TEXT = re.compile(
  r"(?:\b(?:discount|sale ends|promo code|special offer|% off)\b|\d+\s*%\s+off\b)",
  re.IGNORECASE,
)
_SURVEY = re.compile(r"\b(?:survey|questionnaire)\b|问卷|問卷", re.IGNORECASE)
_EVENT = re.compile(
  r"\b(?:webinar|workshop|live stream|livestream|meetup|register|registration|"
  r"book (?:a|your) (?:call|demo)|schedule (?:a|your) (?:call|demo))\b",
  re.IGNORECASE,
)


def _destination_kind(url: str, label: str) -> str:
  parts = urlsplit(url)
  host = (parts.hostname or "").removeprefix("www.")
  path = parts.path.strip("/").split("/")
  if host == "github.com":
    if len(path) >= 4 and path[2] == "pull" and path[3].isdigit():
      return "pull_request"
    if len(path) == 2:
      return "repository"
    if len(path) == 1 and path[0]:
      return "profile"
  if host in {"x.com", "twitter.com", "bsky.app"}:
    return "post" if ("status" in path or "post" in path) else "profile"
  if host in {"youtu.be", "youtube.com", "vimeo.com", "loom.com"} or host.endswith(
    (".youtube.com", ".loom.com")
  ):
    return "video"
  if (
    host == "forms.gle"
    or host.endswith((".typeform.com", ".surveymonkey.com"))
    or _SURVEY.search(label)
  ):
    return "survey"
  if host == "meetup.com" and len(path) == 3 and path[1] == "events" and path[2].isdigit():
    return "event"
  if host in {
    "cal.com",
    "calendly.com",
    "calendar.app.google",
    "calendar.google.com",
    "lu.ma",
    "luma.com",
    "eventbrite.com",
  } or _EVENT.search(label):
    return "event"
  return "site" if not parts.path.strip("/") and not parts.query else "web"


_DESTINATION_ROLES = {"profile": "credit", "event": "action", "survey": "action"}


def _role(entry: _Entry) -> str | None:
  if entry.excluded or _CONTROL_LABEL.fullmatch(entry.title.rstrip("!。.")):
    return None
  if entry.role == "promotion" or any(
    _promotional(text) or _PROMOTION_TEXT.search(text)
    for text in (entry.title, entry.section or "", entry.note or "")
  ):
    return "promotion"
  return entry.role


def discover_references(*, html: str | None, text: str | None) -> list[Reference]:
  """Read the archive offline and merge appearances of the same direct URL."""
  entries = [*_text_entries(text or ""), *_html_entries(html or "")]
  titled: dict[str, list[_Entry]] = defaultdict(list)
  for entry in entries:
    if entry.title:
      titled[_key(entry.title)].append(entry)

  @cache
  def context(title: str, structured: bool) -> tuple[bool, str | None, str | None] | None:
    """Resolve shared context once per title in this message, never across mail."""
    matches = titled.get(title, [])
    promoted = any(_role(other) == "promotion" for other in matches)
    if structured:
      matches = [other for other in matches if other.role == "recommendation"]
      targets = {_url_identity(u) for other in matches if (u := _direct_url(other.url))}
      if len(targets) > 1:
        return None
    return (
      promoted,
      next((m.section for m in matches if m.section), None),
      next((m.note for m in matches if m.note), None),
    )

  found: dict[_Destination, Reference] = {}
  for entry in entries:
    role = _role(entry)
    if role is None or (url := _direct_url(entry.url)) is None:
      continue
    shared = context(_key(entry.title), role == "recommendation")
    if shared is None:
      continue
    promoted, section, note = shared
    identity = _url_identity(url)
    kind = _destination_kind(url, entry.title or entry.note or "")
    if promoted or role == "promotion":
      role = "promotion"
    else:
      role = _DESTINATION_ROLES.get(kind, role)
    old = found.get(identity) or Reference(url, url, None, None, role)
    note = old.note or entry.note or note
    found[identity] = Reference(
      (old.title if old.title != old.url else entry.title) or url,
      old.url,
      old.section or entry.section or section,
      note[:800] if note else None,
      old.role if old.role == "promotion" or role == "inline" else role,
      old.kind if kind == "web" else kind,
    )
  return list(found.values())
