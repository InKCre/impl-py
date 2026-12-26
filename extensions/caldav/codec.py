import base64
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import mimetypes
import re
from typing import Any
from urllib.parse import unquote_to_bytes

import vobject  # pyrefly: ignore[untyped-import]

from .schema import PropertyLink

TEXT_PROPERTIES = frozenset({"TEL", "EMAIL", "URL", "NOTE", "DESCRIPTION"})
MEDIA_PROPERTIES = frozenset({"PHOTO", "LOGO", "SOUND", "ATTACH"})
CALENDAR_COMPONENTS = frozenset({"VEVENT", "VTODO", "VJOURNAL"})


@dataclass
class PropertyValue:
  link: PropertyLink
  value: str | bytes


def components(document: Any) -> dict[tuple[str, str, str] | None, Any]:
  if document.name == "VCARD":
    return {None: document}
  result: dict[tuple[str, str, str] | None, Any] = {}
  for component in document.components():
    if component.name not in CALENDAR_COMPONENTS:
      continue
    recurrence = component.contents.get("recurrence-id", [])
    key = (
      component.name,
      str(component.getChildValue("uid", "")),
      recurrence[0].serialize().strip() if recurrence else "",
    )
    if key in result:
      raise ValueError("Duplicate DAV component identity")
    result[key] = component
  return result


def resource_uid(text: str) -> str:
  parsed = vobject.readOne(text)
  if parsed.name == "VCARD":
    return str(parsed.getChildValue("uid", ""))
  uids = {key[1] for key in components(parsed) if key is not None}
  if len(uids) != 1:
    raise ValueError("DAV calendar resource must have exactly one UID")
  return uids.pop()


def declared_media_type(prop: Any) -> str | None:
  for name in ("FMTTYPE", "MEDIATYPE"):
    if prop.params.get(name):
      return prop.params[name][0].lower()
  if prop.name in MEDIA_PROPERTIES:
    for kind in prop.params.get("TYPE", []):
      if "/" in kind:
        return kind.lower()
      guessed = mimetypes.guess_type("file." + kind.lower())[0]
      if guessed:
        return guessed
  return None


def extract(
  text: str,
  *,
  linked_descriptions: Iterable[PropertyValue] = (),
  preserve_inline: bool = False,
) -> tuple[str, list[PropertyValue]]:
  document = vobject.readOne(text)
  properties = []
  linked_values = defaultdict(list)
  for field in sorted(linked_descriptions, key=lambda item: item.link.position):
    link = field.link
    if link.name == "DESCRIPTION":
      linked_values[link.component, link.alarm].append(field.value)
  targets: list[tuple[tuple[str, str, str] | None, int | None, Any]] = []
  for key, component in components(document).items():
    targets.append((key, None, component))
    targets.extend(
      (key, index, alarm)
      for index, alarm in enumerate(component.contents.get("valarm", []))
    )
  for key, alarm, component in targets:
    for name, values in list(component.contents.items()):
      property_name = name.upper()
      if (
        key is not None
        and property_name == "DESCRIPTION"
        and [prop.value for prop in values] != linked_values.get((key, alarm))
      ):
        continue
      if property_name not in TEXT_PROPERTIES | MEDIA_PROPERTIES | {"RELATED-TO"}:
        continue
      for position, prop in enumerate(values):
        value = prop.value
        representation = "text"
        media_type = declared_media_type(prop)
        if prop.name == "RELATED-TO":
          representation = "reference"
        elif prop.name == "URL":
          representation = "uri"
        elif prop.name in MEDIA_PROPERTIES:
          if isinstance(value, bytes):
            representation = "binary"
          elif str(value).lower().startswith("data:"):
            header, payload = str(value).split(",", 1)
            media_type = header[5:].split(";", 1)[0] or "text/plain"
            value = (
              base64.b64decode("".join(payload.split()), validate=True)
              if header.lower().endswith(";base64")
              else unquote_to_bytes(payload)
            )
            representation = "data-uri"
          elif any(v.upper() == "BASE64" for v in prop.params.get("ENCODING", [])):
            value = base64.b64decode("".join(str(value).split()), validate=True)
            representation = "binary"
          else:
            representation = "uri"
        if not isinstance(value, (str, bytes)):
          raise ValueError(f"Unsupported DAV property value: {prop.name}")
        properties.append(
          PropertyValue(
            PropertyLink(
              component=key,
              alarm=alarm,
              name=prop.name,
              params=prop.params,
              group=prop.group,
              position=position,
              representation=representation,
              media_type=media_type,
            ),
            value,
          )
        )
      del component.contents[name]
  # Graph saves must preserve the full wire representation chosen at PUT.
  if preserve_inline and not properties and text.startswith("BEGIN:VCALENDAR\r\n"):
    return text, properties
  return document.serialize(validate=False), properties


def compose(remainder: str, properties: list[PropertyValue]) -> str:
  # An inline calendar is already the full wire representation.
  if not properties and remainder.startswith("BEGIN:VCALENDAR\r\n"):
    return remainder
  document = vobject.readOne(remainder)
  targets = components(document)
  seen = set()

  def target_for(link):
    target = targets.get(link.component)
    if target is not None and link.alarm is not None:
      alarms = target.contents.get("valarm", [])
      target = alarms[link.alarm] if link.alarm < len(alarms) else None
    return target

  for field in properties:
    target = target_for(field.link)
    if target is not None and field.link.name.lower() in target.contents:
      raise ValueError("DAV property has both native and graph authority")
  for field in sorted(properties, key=lambda p: p.link.position):
    link = field.link
    target = target_for(link)
    if target is None:
      raise ValueError("DAV property refers to a missing component")
    identity = (link.component, link.alarm, link.name, link.position)
    if identity in seen:
      raise ValueError("Duplicate DAV property position")
    seen.add(identity)
    prop = target.add(link.name)
    prop.params = {name: list(values) for name, values in link.params.items()}
    prop.group = link.group
    value = field.value
    if link.representation in ("binary", "data-uri"):
      if not isinstance(value, bytes):
        raise ValueError("DAV binary property requires bytes")
      encoded = base64.b64encode(value).decode("ascii")
      if link.representation == "data-uri":
        value = f"data:{link.media_type or 'application/octet-stream'};base64,{encoded}"
      elif document.name != "VCARD":
        value = encoded
        prop.encoded = True
    if document.name != "VCARD" and link.representation in ("uri", "data-uri"):
      prop.encoded = True
    elif link.representation not in ("binary", "data-uri") and not isinstance(value, str):
      raise ValueError("DAV text property requires text")
    prop.value = value
  return document.serialize(validate=False)


def _content_lines(text: str) -> Counter[str]:
  # Compare the validated serialization with its source, allowing field order
  # and RFC 5545 line folding to differ, but not repairs or added fields.
  return Counter(re.sub(r"\r\n[ \t]", "", text).split("\r\n"))


def normalize(text: str, *, submitted_task: bytearray | None = None) -> str:
  remainder, properties = extract(text)
  if (
    submitted_task is not None
    and not properties
    and submitted_task.startswith(b"BEGIN:VCALENDAR\r\n")
    and submitted_task.endswith(b"END:VCALENDAR\r\n")
  ):
    try:
      original = submitted_task.decode()
    except UnicodeDecodeError:
      return remainder
    if _content_lines(original) == _content_lines(remainder):
      return original
  return compose(remainder, properties)


def task_payload(text: str) -> str | None:
  """Compare tasks without writer metadata or an explicit default calendar scale."""
  document = vobject.readOne(text)
  if document.name != "VCALENDAR" or "method" in document.contents:
    return None
  tasks = components(document)
  if not tasks or any(key is None or key[0] != "VTODO" for key in tasks):
    return None
  # Keep the stored representation when another writer merely re-exports it.
  # RFC 5545 §3.7.1 defaults to GREGORIAN. No other scale is interchangeable.
  for name in ("prodid", "calscale"):
    fields = document.contents.get(name, ())
    if len(fields) == 1 and not fields[0].params and not fields[0].group:
      if name == "prodid" or fields[0].value.upper() == "GREGORIAN":
        del document.contents[name]
  for task in tasks.values():
    stamps = task.contents.get("dtstamp", ())
    if (
      len(stamps) == 1
      and isinstance(stamps[0].value, datetime)
      and not stamps[0].params
      and not stamps[0].group
    ):
      stamps[0].value = datetime(1970, 1, 1, tzinfo=stamps[0].value.tzinfo)
    modified = task.contents.get("last-modified", ())
    if len(modified) == 1 and not modified[0].params and not modified[0].group:
      del task.contents["last-modified"]
  return document.serialize(validate=False)


def complete_task(document: Any, completed_at: datetime) -> bool:
  """Apply one explicit completion to the current resource, leaving alarms untouched."""
  if document.name != "VCALENDAR" or "method" in document.contents:
    return False
  primary = [c for c in document.components() if c.name != "VTIMEZONE"]
  if len(primary) != 1 or primary[0].name != "VTODO":
    return False
  task = primary[0]
  if task.contents.keys() & {
    "recurrence-id",
    "rrule",
    "rdate",
    "exdate",
    "exrule",
    "organizer",
    "attendee",
  } or task.getChildValue("status", "NEEDS-ACTION").upper() not in {
    "NEEDS-ACTION",
    "IN-PROCESS",
    "COMPLETED",
  }:
    return False
  for key, value in (
    ("status", "COMPLETED"),
    ("percent-complete", "100"),
    ("completed", completed_at.astimezone(vobject.icalendar.utc)),
  ):
    task.contents.pop(key, None)
    task.add(key).value = value
  return True
