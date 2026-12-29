"""Preview or create local PIM resources in an existing InKCre DAV collection."""

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
import getpass
from hashlib import sha256
import os
from pathlib import Path
import re
import sys
import warnings
from urllib.parse import unquote, urljoin, urlsplit
import xml.etree.ElementTree as ET

import httpx
import vobject  # pyrefly: ignore[untyped-import]

CALENDAR = {"VEVENT", "VTODO", "VJOURNAL"}
DAV = "{DAV:}"
CALDAV = "{urn:ietf:params:xml:ns:caldav}"
CARDDAV = "{urn:ietf:params:xml:ns:carddav}"
PROPERTIES = (
  '<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
  "<D:prop><D:resourcetype/><C:supported-calendar-component-set/></D:prop>"
  "</D:propfind>"
)
MAX_RESOURCE_SIZE = 8 * 1024 * 1024


class ImportProblem(ValueError):
  """A safe, actionable error without the DAV document or credentials."""


@dataclass
class WireComponent:
  name: str
  lines: list[str] = field(default_factory=list)
  children: list["WireComponent"] = field(default_factory=list)

  def key(self) -> tuple:
    # Keep the component boundaries and each property's complete value. The
    # server may reorder fields or fold lines differently when serializing.
    return (
      self.name,
      tuple(sorted((property_key(line) for line in self.lines), key=lambda p: p[:2])),
      tuple(sorted(child.key() for child in self.children)),
    )

  def text(self) -> str:
    return (
      f"BEGIN:{self.name}\r\n"
      + "".join(line + "\r\n" for line in self.lines)
      + "".join(child.text() for child in self.children)
      + f"END:{self.name}\r\n"
    )

  def properties(self, name: str) -> list[tuple]:
    return [key for line in self.lines if (key := property_key(line))[0] == name]


def property_key(line: str) -> tuple:
  name, params, value, group = vobject.base.parseLine(line)
  return (
    name.upper(),
    group or "",
    tuple(sorted(tuple([param[0].upper(), *param[1:]]) for param in params)),
    value,
  )


def read_wire(text: str) -> list[WireComponent]:
  # Unfold only RFC line continuations. Preserve the actual wire property
  # values, which some vObject behaviors cannot round-trip losslessly.
  stack: list[WireComponent] = []
  documents: list[WireComponent] = []
  unfolded = re.sub(r"(?:\r\n|\n|\r)[ \t]", "", text)
  for line in re.split(r"\r\n|\n|\r", unfolded):
    if not line:
      continue
    try:
      name, group, params, value = property_key(line)
    except Exception:
      raise ImportProblem("invalid DAV content line") from None
    if name == "BEGIN":
      if group or params or not value:
        raise ImportProblem("invalid component opening")
      stack.append(WireComponent(value.upper()))
    elif name == "END":
      if group or params or not stack or stack[-1].name != value.upper():
        raise ImportProblem("unmatched component closing")
      component = stack.pop()
      if stack:
        stack[-1].children.append(component)
      else:
        documents.append(component)
    elif not stack:
      raise ImportProblem("property outside a DAV component")
    else:
      stack[-1].lines.append(line)
  if stack or not documents:
    raise ImportProblem("incomplete or empty DAV document")
  return documents


def uid(component: WireComponent) -> str:
  fields = component.properties("UID")
  if len(fields) != 1:
    raise ImportProblem("each resource component must have exactly one native UID")
  values = vobject.icalendar.stringToTextValues(fields[0][-1])
  if len(values) != 1 or not values[0].strip():
    raise ImportProblem("missing or unsupported native UID")
  return values[0]


@dataclass
class Resource:
  uid: str
  kind: str
  wire: WireComponent

  @property
  def href(self) -> str:
    suffix = ".vcf" if self.kind == "VCARD" else ".ics"
    return sha256(self.uid.encode()).hexdigest() + suffix

  @property
  def content(self) -> bytes:
    return self.wire.text().encode()

  @property
  def content_type(self) -> str:
    return "text/vcard" if self.kind == "VCARD" else "text/calendar"

  def check_roundtrip(self) -> None:
    if len(self.content) > MAX_RESOURCE_SIZE:
      raise ImportProblem("resource exceeds the InKCre 8 MiB resource limit")
    try:
      document = vobject.readOne(self.wire.text())
      native = (
        [document]
        if self.kind == "VCARD"
        else [child for child in document.components() if child.name in CALENDAR]
      )
      if any(str(child.getChildValue("uid", "")) != self.uid for child in native):
        raise ImportProblem("native UID cannot be preserved")
      serialized = read_wire(document.serialize())
    except ImportProblem:
      raise
    except Exception:
      raise ImportProblem("invalid DAV resource for the InKCre parser") from None
    if len(serialized) != 1 or serialized[0].key() != self.wire.key():
      raise ImportProblem("DAV parser would change resource content; review the source")


def partition(document: WireComponent) -> list[Resource]:
  if document.name == "VCARD":
    return [Resource(uid(document), "VCARD", document)]
  if document.name != "VCALENDAR":
    raise ImportProblem("expected VCARD or VCALENDAR")
  timezones = [child for child in document.children if child.name == "VTIMEZONE"]
  groups: dict[tuple[str, str], list[WireComponent]] = defaultdict(list)
  for child in document.children:
    if child.name in CALENDAR:
      groups[(child.name, uid(child))].append(child)
    elif child.name != "VTIMEZONE":
      raise ImportProblem("unsupported calendar component")
  if not groups:
    raise ImportProblem("calendar document contains no event, task or journal")
  return [
    Resource(identity, kind, WireComponent("VCALENDAR", document.lines, timezones + items))
    for (kind, identity), items in groups.items()
  ]


def merge(existing: Resource, incoming: Resource) -> None:
  if existing.kind != incoming.kind:
    raise ImportProblem("same source UID belongs to different resource types")
  if existing.wire.key() == incoming.wire.key():
    return
  if existing.kind == "VCARD":
    raise ImportProblem("different source contacts have the same UID")
  # Multiple exports may hold separate parts of a recurring event. Merge
  # only with the same calendar metadata and unambiguous timezone definitions.
  if (
    WireComponent("VCALENDAR", existing.wire.lines).key()
    != WireComponent("VCALENDAR", incoming.wire.lines).key()
  ):
    raise ImportProblem("calendar metadata differs for the same source UID")
  existing.wire.children.extend(incoming.wire.children)


def deduplicate_components(resource: Resource) -> None:
  if resource.kind == "VCARD":
    return
  unique: dict[tuple, WireComponent] = {}
  for component in resource.wire.children:
    if component.name == "VTIMEZONE":
      fields = component.properties("TZID")
      if len(fields) != 1:
        raise ImportProblem("timezone must have exactly one TZID")
      identity = ("VTIMEZONE", fields[0][-1])
    else:
      fields = component.properties("RECURRENCE-ID")
      if len(fields) > 1:
        raise ImportProblem("multiple recurrence IDs on one component")
      identity = (component.name, tuple(fields))
    previous = unique.get(identity)
    if previous and previous.key() != component.key():
      raise ImportProblem("conflicting source components for the same UID or timezone")
    unique[identity] = component
  resource.wire.children = list(unique.values())


def input_files(paths: list[Path]) -> list[Path]:
  files = set()
  for path in paths:
    if path.is_symlink():
      raise ImportProblem(f"refusing symbolic link {str(path)!r}")
    if path.is_dir():
      matches = []
      for child in path.rglob("*"):
        if child.is_symlink():
          raise ImportProblem(f"refusing symbolic link {str(child)!r}")
        if child.is_file() and child.suffix.lower() in {".ics", ".vcf"}:
          matches.append(child)
    else:
      matches = [path] if path.is_file() and path.suffix.lower() in {".ics", ".vcf"} else []
    if not matches:
      raise ImportProblem(f"no .ics or .vcf input at {str(path)!r}")
    files.update(matches)
  return sorted(files)


def load_resources(paths: list[Path]) -> list[Resource]:
  resources: dict[str, Resource] = {}
  for path in input_files(paths):
    try:
      documents = read_wire(path.read_text(encoding="utf-8-sig"))
      for document in documents:
        expected = "VCARD" if path.suffix.lower() == ".vcf" else "VCALENDAR"
        if document.name != expected:
          raise ImportProblem("document type does not match file suffix")
        for resource in partition(document):
          if resource.uid in resources:
            merge(resources[resource.uid], resource)
          else:
            resources[resource.uid] = resource
    except (OSError, UnicodeError):
      raise ImportProblem(f"cannot read UTF-8 input {str(path)!r}") from None
    except ImportProblem as error:
      raise ImportProblem(f"{str(path)!r}: {error}") from None
  for resource in resources.values():
    try:
      deduplicate_components(resource)
      resource.check_roundtrip()
    except ImportProblem as error:
      raise ImportProblem(f"UID {resource.uid!r}: {error}") from None
  return list(resources.values())


def collection_url(value: str) -> str:
  try:
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
      raise ValueError
    url = urlsplit(value)
    if url.port is not None and not 0 < url.port <= 65535:
      raise ValueError
    path = unquote(url.path).rstrip("/")
    if (
      not url.hostname
      or url.username is not None
      or url.password is not None
      or url.query
      or url.fragment
      or any(part in (".", "..") for part in path.split("/"))
      or not re.search(r"/caldav/inkcre/[^/]+$", path)
      or (
        url.scheme != "https"
        and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
      )
    ):
      raise ValueError
  except ValueError:
    raise ImportProblem(
      "use an HTTPS or loopback HTTP InKCre /caldav/inkcre/<collection>/ URL "
      "without credentials"
    ) from None
  return value.rstrip("/") + "/"


@dataclass
class Collection:
  url: str
  kinds: set[str]
  resources: dict[str, list[Resource]]
  hrefs: set[str]


def request(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
  try:
    return client.request(method, url, **kwargs)
  except (httpx.HTTPError, httpx.InvalidURL):
    raise ImportProblem(
      f"{method} transport error; check the connection and rerun"
    ) from None


def successful_props(response: ET.Element) -> dict[str, ET.Element]:
  return {
    prop.tag: prop
    for propstat in response.findall(DAV + "propstat")
    if (propstat.findtext(DAV + "status") or "").split()[1:2] == ["200"]
    for properties in propstat.findall(DAV + "prop")
    for prop in properties
  }


def member_url(collection: str, href: str) -> tuple[str, str]:
  # A DAV href is supplied by the server. Never pass auth to another origin
  # or to a target outside the selected collection.
  resolved = urlsplit(urljoin(collection, href))
  base = urlsplit(collection)
  if (
    (resolved.scheme, resolved.netloc) != (base.scheme, base.netloc)
    or resolved.query
    or resolved.fragment
  ):
    raise ImportProblem("unexpected DAV href origin")
  basepath = unquote(base.path)
  path = unquote(resolved.path)
  if path.rstrip("/") == basepath.rstrip("/"):
    return "", collection
  if not path.startswith(basepath):
    raise ImportProblem("DAV response lists a resource outside the selected collection")
  name = path[len(basepath) :]
  if not name or "/" in name or name in (".", "..") or "\\" in name:
    raise ImportProblem("unexpected DAV member path")
  return name, resolved.geturl()


def read_resource(client: httpx.Client, url: str) -> Resource:
  response = request(client, "GET", url)
  if response.status_code != 200:
    raise ImportProblem(f"GET failed (HTTP {response.status_code})")
  try:
    documents = read_wire(response.content.decode("utf-8"))
    if len(documents) != 1:
      raise ImportProblem("DAV resource consists of multiple documents")
    resources = partition(documents[0])
    if len(resources) != 1:
      raise ImportProblem("DAV resource contains multiple UIDs or component types")
    return resources[0]
  except UnicodeError:
    raise ImportProblem("DAV resource is not UTF-8") from None


def inspect_collection(client: httpx.Client, url: str) -> Collection:
  response = request(
    client,
    "PROPFIND",
    url,
    headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
    content=PROPERTIES,
  )
  if response.status_code != 207:
    raise ImportProblem(f"PROPFIND failed (HTTP {response.status_code})")
  try:
    document = ET.fromstring(response.content)
  except ET.ParseError:
    raise ImportProblem("invalid DAV collection response") from None
  if document.tag != DAV + "multistatus":
    raise ImportProblem("expected a DAV multistatus response")
  kinds: set[str] = set()
  members: dict[str, str] = {}
  found_collection = False
  for item in document.findall(DAV + "response"):
    href = item.findtext(DAV + "href")
    if not href:
      raise ImportProblem("DAV response omitted member href")
    name, target = member_url(url, href)
    props = successful_props(item)
    resource_type = props.get(DAV + "resourcetype")
    if resource_type is None:
      raise ImportProblem("cannot verify DAV member resource type")
    if name:
      if resource_type.find(DAV + "collection") is not None or name in members:
        raise ImportProblem("unexpected nested or duplicate DAV member")
      members[name] = target
    else:
      if found_collection or resource_type.find(DAV + "collection") is None:
        raise ImportProblem("target is not a single DAV collection")
      found_collection = True
      if resource_type.find(CARDDAV + "addressbook") is not None:
        kinds = {"VCARD"}
      elif resource_type.find(CALDAV + "calendar") is not None:
        supported = props.get(CALDAV + "supported-calendar-component-set")
        kinds = (
          CALENDAR.copy()
          if supported is None
          else {comp.get("name", "").upper() for comp in supported.findall(CALDAV + "comp")}
        )
  if not found_collection or not kinds:
    raise ImportProblem("target is not an existing supported DAV collection")
  resources: dict[str, list[Resource]] = defaultdict(list)
  for target in members.values():
    resource = read_resource(client, target)
    resources[resource.uid].append(resource)
  return Collection(url, kinds, resources, set(members))


def plan(resource: Resource, collection: Collection) -> tuple[str, str]:
  if resource.kind not in collection.kinds:
    return "conflict", "resource type is not supported by the selected collection"
  existing = collection.resources.get(resource.uid, [])
  if existing:
    if len(existing) == 1 and existing[0].wire.key() == resource.wire.key():
      return "skip", "identical native UID and content already exist"
    return "conflict", "native UID already exists with different or ambiguous content"
  if resource.href in collection.hrefs:
    return "conflict", "deterministic resource name is already occupied"
  return "create", "new native UID"


def create(
  client: httpx.Client, collection: Collection, resource: Resource
) -> tuple[str, str]:
  target = collection.url + resource.href
  try:
    response = request(
      client,
      "PUT",
      target,
      content=resource.content,
      headers={"If-None-Match": "*", "Content-Type": resource.content_type},
    )
    if response.status_code in (409, 412):
      return (
        "conflict",
        f"server rejected conditional creation (HTTP {response.status_code})",
      )
    if response.status_code != 201:
      return "failed", f"PUT did not confirm creation (HTTP {response.status_code})"
    stored = read_resource(client, target)
    if stored.uid != resource.uid or stored.wire.key() != resource.wire.key():
      return "failed", "created resource differs on read-back; inspect it before retrying"
    return "created", "verified by reading back UID and content"
  except ImportProblem as error:
    return "failed", str(error)


def run(client: httpx.Client, url: str, resources: list[Resource], *, apply: bool) -> int:
  collection = inspect_collection(client, url)
  counts: dict[str, int] = defaultdict(int)
  for resource in resources:
    status, reason = plan(resource, collection)
    if status == "create" and apply:
      status, reason = create(client, collection, resource)
    counts[status] += 1
    print(f"{status:8} {resource.kind} UID={resource.uid!r} — {reason}")
  mode = "apply" if apply else "preview"
  print(f"{mode}: " + ", ".join(f"{key}={count}" for key, count in sorted(counts.items())))
  return int(bool(counts["conflict"] or counts["failed"]))


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
    "--collection", required=True, help="existing InKCre DAV collection URL"
  )
  parser.add_argument(
    "--apply", action="store_true", help="create new resources after preflight"
  )
  parser.add_argument("paths", type=Path, nargs="+", help=".ics, .vcf or vdir directories")
  args = parser.parse_args()
  try:
    url = collection_url(args.collection)
    resources = load_resources(args.paths)
    password = os.environ.get("INKCRE_DAV_PASSWORD")
    if password is None:
      if not sys.stdin.isatty():
        raise ImportProblem("set INKCRE_DAV_PASSWORD or use an interactive terminal")
      with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
          password = getpass.getpass("InKCre DAV password: ")
        except getpass.GetPassWarning:
          raise ImportProblem("cannot read the DAV password without echo") from None
    if not password:
      raise ImportProblem("DAV password is empty")
    with httpx.Client(
      auth=("inkcre", password),
      follow_redirects=False,
      trust_env=False,
      timeout=30.0,
      headers={"User-Agent": "InKCre local DAV import"},
    ) as client:
      return run(client, url, resources, apply=args.apply)
  except (EOFError, KeyboardInterrupt):
    print("Import interrupted; rerun to check the current collection.", file=sys.stderr)
  except ImportProblem as error:
    print(f"Import stopped: {error}", file=sys.stderr)
  return 1


if __name__ == "__main__":
  raise SystemExit(main())
