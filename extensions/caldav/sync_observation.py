"""Retain the versions DAV clients exchanged, without calendar content."""

from gzip import GzipFile
from hashlib import sha256
from io import BytesIO
import re
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zlib import error as ZlibError

from fastapi import Request, Response

from inkcre_core.libs.obsrv.runtime import current_observability
from inkcre_core.libs.obsrv.telemetry import emit_event

_DAV = "{DAV:}"
_CALDAV = "{urn:ietf:params:xml:ns:caldav}"
_REPORTS = {
  _CALDAV + "calendar-query": "calendar-query",
  _CALDAV + "calendar-multiget": "calendar-multiget",
  _DAV + "sync-collection": "sync-collection",
}
_ETAG = re.compile(r'"([a-f0-9]{64})"')
_MAX_XML = 1024 * 1024
_MAX_REPORT_REQUEST = 32 * 1024
_MAX_VERSIONS = 32


def resource_key(path: str) -> str:
  return sha256(path.strip("/").encode()).hexdigest()[:24]


def _version(etag: str) -> str | None:
  match = _ETAG.fullmatch(etag)
  return match[1] if match else None


def _client_family(user_agent: str) -> str:
  agent = user_agent.lower()
  if "davx5" in agent or "davx⁵" in agent:
    return "davx5"
  if "tasks.org" in agent:
    return "tasks-org"
  if any(name in agent for name in ("dataaccessd", "remindd", "calendaragent", "davkit")):
    return "apple-dav"
  return "other"


def _report_data(body: bytearray) -> tuple[str, bool]:
  if len(body) > _MAX_REPORT_REQUEST:
    return "other", False
  try:
    report = ElementTree.fromstring(body)
  except ElementTree.ParseError:
    return "other", False
  return _REPORTS.get(report.tag, "other"), (
    report.find(f"{_DAV}prop/{_CALDAV}calendar-data") is not None
  )


def _delivered_versions(response: Response, prefix: str) -> tuple[list[str], bool]:
  body = response.body
  if len(body) > _MAX_XML:
    return [], True
  try:
    if response.headers.get("content-encoding") == "gzip":
      with GzipFile(fileobj=BytesIO(body)) as compressed:
        body = compressed.read(_MAX_XML + 1)
      if len(body) > _MAX_XML:
        return [], True
    root = ElementTree.fromstring(body)
  except (ElementTree.ParseError, OSError, EOFError, ZlibError):
    return [], True
  prefix = prefix.rstrip("/") + "/"
  versions = []
  for entry in root.findall(f"{_DAV}response"):
    href = entry.findtext(f"{_DAV}href")
    props = entry.find(f"{_DAV}propstat/{_DAV}prop/{_CALDAV}calendar-data/..")
    if not href or props is None:
      continue
    try:
      path = unquote(urlsplit(href).path)
    except ValueError:
      continue
    etag = _version(props.findtext(f"{_DAV}getetag", ""))
    if etag is not None and path.startswith(prefix):
      if len(versions) == _MAX_VERSIONS:
        return versions, True
      versions.append(f"{resource_key(path.removeprefix(prefix))}:{etag}")
  return versions, False


def observe_exchange(
  request: Request,
  dav_path: str,
  script_name: str,
  body: bytearray,
  response: Response,
) -> None:
  method = request.method
  resource_request = (
    method in {"GET", "PUT", "DELETE"} and dav_path.strip("/").count("/") >= 2
  )
  if (method != "REPORT" and not resource_request) or current_observability() is None:
    return
  attrs: dict[str, int | bool | str | list[str]] = {
    "inkcre.operation": "caldav.exchange",
    "http.request.method": method,
    "http.response.status_code": response.status_code,
    "inkcre.caldav.client": _client_family(request.headers.get("user-agent", "")),
    "inkcre.caldav.path_key": resource_key(dav_path),
  }
  if method == "REPORT":
    report, calendar_data = _report_data(body)
    attrs["inkcre.caldav.report"] = report
    if calendar_data and response.status_code == 207:
      versions, limited = _delivered_versions(response, script_name)
      attrs["inkcre.caldav.delivered_versions"] = versions
      attrs["inkcre.caldav.versions_limited"] = limited
  else:
    version = _version(response.headers.get("etag", ""))
    if version is not None:
      attrs["inkcre.caldav.version"] = version
    expected = _version(request.headers.get("if-match", ""))
    if expected is not None:
      attrs["inkcre.caldav.if_match"] = expected
  emit_event("caldav.exchange", attrs)
