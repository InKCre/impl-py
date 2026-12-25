from collections import defaultdict
from datetime import UTC, datetime
from gzip import GzipFile
from hashlib import sha256
from io import BytesIO
import json
import re
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zlib import error as ZlibError

from fastapi import Request, Response
from joserfc import jwe
from joserfc.jwk import ECKey
import vobject  # pyrefly: ignore[untyped-import]

from inkcre_core.libs.obsrv.runtime import current_observability, record_event
from inkcre_core.libs.obsrv.telemetry import emit_event

from .storage import put_state, resource_key, sync_state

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
_MAX_TASK_DETAIL = 32 * 1024
_TASK_FIELD_CATEGORIES = {
  "prodid": "producer",
  "calscale": "calendar-scale",
  "created": "creation-time",
  "dtstamp": "revision-time",
  "last-modified": "revision-time",
  "sequence": "sequence",
  "summary": "title",
  "description": "description",
  "due": "schedule",
  "dtstart": "schedule",
  "vtimezone": "schedule",
  "status": "completion",
  "completed": "completion",
  "percent-complete": "completion",
  "x-apple-sort-order": "sort-order",
}


def _task_details(text: str):
  if len(text) > _MAX_TASK_DETAIL:
    return None
  (document,) = vobject.readComponents(text)
  tasks = document.contents.get("vtodo", [])
  if (
    document.name != "VCALENDAR"
    or len(tasks) != 1
    or any(child.name not in {"VTODO", "VTIMEZONE"} for child in document.components())
  ):
    return None
  task = document.vtodo
  fields = defaultdict(list)
  for index, component in enumerate((document, task, *task.contents.get("valarm", []))):
    for name, properties in sorted(component.contents.items()):
      if name in {"vtodo", "valarm"}:
        continue
      if component.name == "VALARM":
        category = "alarm-acknowledgment" if name == "acknowledged" else "alarm"
      else:
        category = _TASK_FIELD_CATEGORIES.get(name, "other")
      fields[category].extend(
        (index, name, prop.serialize(validate=False)) for prop in properties
      )
  status = task.getChildValue("status", "").upper()
  completed = task.getChildValue("completed")
  completion_time = (
    completed.astimezone(UTC).isoformat()
    if isinstance(completed, datetime) and completed.tzinfo is not None
    else None
  )
  return (
    fields,
    status == "COMPLETED" or (not status and completion_time is not None),
    completion_time,
  )


def _put_condition(request: Request) -> str:
  """Classify version checks without recording arbitrary header values."""
  matches = request.headers.getlist("if-match")
  excludes = request.headers.getlist("if-none-match")
  if not matches and not excludes:
    return "missing"
  if not matches and excludes == ["*"]:
    return "create"
  if matches == ["*"] and not excludes:
    return "wildcard"
  if len(matches) == 1 and not excludes and _version(matches[0]):
    return "version"
  return "other"


def _record_snapshot(
  public_key: str | None, current: str, request: str, path_key: str, details: dict
) -> str:
  # Only the selected observation backend should receive the snapshot, never OTLP.
  try:
    payload = json.dumps(
      {"current": current, "request": request}, ensure_ascii=False
    ).encode()
    # ObservationRecord allows 32 parts of 1024 characters. Leave room for JWE headers.
    if len(payload) > 23 * 1024:
      return "too-large"
    if public_key is None:
      field = "plaintext"
      token = payload.decode()
    else:
      field = "jwe"
      token = jwe.encrypt_compact(
        {"alg": "ECDH-ES", "enc": "A256GCM"}, payload, ECKey.import_key(public_key)
      )
    record_event(
      "caldav.conflict",
      {
        "inkcre.operation": "caldav.conflict",
        "inkcre.caldav.path_key": path_key,
        "inkcre.caldav.conflict.current_version": details[
          "inkcre.caldav.conflict.current_version"
        ],
        "inkcre.caldav.conflict.request_version": details[
          "inkcre.caldav.conflict.request_version"
        ],
        f"inkcre.caldav.conflict.{field}": [
          token[i : i + 1024] for i in range(0, len(token), 1024)
        ],
      },
    )
    return "encrypted" if public_key is not None else "plaintext"
  except Exception:
    # Never include exception text, plaintext or key material in the fallback event.
    return "failed"


def _put_details(body: bytearray, status: int, path_key: str):
  state = put_state.get()
  if state is None or state.previous is None or len(body) > _MAX_TASK_DETAIL:
    return {}
  conflict = status in (412, 428)
  if not conflict and not 200 <= status < 300:
    return {}
  try:
    before = _task_details(state.previous)
    incoming = body.decode() if conflict else state.stored
    after = (
      before
      if incoming == state.previous
      else (_task_details(incoming) if incoming is not None else None)
    )
  except Exception:
    # Diagnostic parsing must preserve the outcome of the completed DAV exchange.
    return {}
  if before is None or after is None:
    return {}
  original_fields, original_completed, original_completed_at = before
  updated_fields, updated_completed, completed_at = after
  changed = sorted(
    name
    for name in original_fields.keys() | updated_fields.keys()
    if original_fields.get(name) != updated_fields.get(name)
  )
  if not conflict:
    return {"inkcre.caldav.put.changed_fields": changed}
  details = {
    "inkcre.caldav.conflict.request_version": sha256(body).hexdigest(),
    "inkcre.caldav.conflict.current_version": sha256(state.previous.encode()).hexdigest(),
    "inkcre.caldav.conflict.current_completed": original_completed,
    "inkcre.caldav.conflict.request_completed": updated_completed,
    "inkcre.caldav.conflict.differing_fields": changed,
  }
  if "schedule" in changed:
    details["inkcre.caldav.conflict.schedule_fields"] = [
      field
      for field, category in _TASK_FIELD_CATEGORIES.items()
      if category == "schedule"
      and [p for p in original_fields.get(category, ()) if p[1] == field]
      != [p for p in updated_fields.get(category, ()) if p[1] == field]
    ]
  if "description" in changed:
    if "description" not in original_fields:
      change = "added"
    elif "description" not in updated_fields:
      change = "removed"
    else:
      change = "edited"
    details["inkcre.caldav.conflict.description_change"] = change
  if original_completed_at is not None:
    details["inkcre.caldav.conflict.current_completed_at"] = original_completed_at
  if completed_at is not None:
    details["inkcre.caldav.conflict.request_completed_at"] = completed_at
  # Older hosts have no deployment switch. They must never receive plaintext.
  protected = getattr(current_observability(), "caldav_conflict_privacy", True)
  if incoming is not None and (not protected or state.conflict_public_key is not None):
    details["inkcre.caldav.conflict.snapshot"] = _record_snapshot(
      state.conflict_public_key if protected else None,
      state.previous,
      incoming,
      path_key,
      details,
    )
  return details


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


def _report_request(body: bytearray) -> ElementTree.Element | None:
  if len(body) > _MAX_REPORT_REQUEST:
    return None
  try:
    return ElementTree.fromstring(body)
  except ElementTree.ParseError:
    return None


def _response_xml(response: Response) -> ElementTree.Element | None:
  body = response.body
  if len(body) > _MAX_XML:
    return None
  try:
    if response.headers.get("content-encoding") == "gzip":
      with GzipFile(fileobj=BytesIO(body)) as compressed:
        body = compressed.read(_MAX_XML + 1)
      if len(body) > _MAX_XML:
        return None
    return ElementTree.fromstring(body)
  except (ElementTree.ParseError, OSError, EOFError, ZlibError):
    return None


def _delivered_versions(response: Response, prefix: str) -> tuple[list[str], bool]:
  root = _response_xml(response)
  if root is None:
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
    method in {"GET", "PUT", "DELETE", "PATCH"} and dav_path.strip("/").count("/") >= 2
  )
  sync = sync_state.get()
  sync_discovery = (
    method == "PROPFIND"
    and response.status_code == 207
    and sync is not None
    and bool(sync.returned_tokens)
  )
  if (
    method != "REPORT" and not resource_request and not sync_discovery
  ) or current_observability() is None:
    return
  path_key = resource_key(dav_path)
  attrs: dict[str, int | bool | str | list[str]] = {
    "inkcre.operation": "caldav.exchange",
    "http.request.method": method,
    "http.response.status_code": response.status_code,
    "inkcre.caldav.client": _client_family(request.headers.get("user-agent", "")),
    "inkcre.caldav.path_key": path_key,
  }
  if method == "REPORT":
    report = _report_request(body)
    report_name = _REPORTS.get(report.tag, "other") if report is not None else "other"
    if sync is not None and (sync.returned_tokens or sync.rejection_reason):
      report_name = "sync-collection"
    attrs["inkcre.caldav.report"] = report_name
    if sync is not None and (sync.cache_hits or sync.cache_misses):
      attrs["inkcre.caldav.cache_hits"] = sync.cache_hits
      attrs["inkcre.caldav.cache_misses"] = sync.cache_misses
    if report_name == "sync-collection":
      if response.status_code == 207:
        had_token = (
          sync.request_token_key is not None
          if sync is not None
          else report is not None and bool(report.findtext(_DAV + "sync-token", "").strip())
        )
        attrs["inkcre.caldav.sync"] = "incremental" if had_token else "initial"
      elif response.status_code == 403:
        error = _response_xml(response)
        if error is not None and error.find(_DAV + "valid-sync-token") is not None:
          attrs["inkcre.caldav.sync"] = "invalid-token"
          attrs["inkcre.caldav.sync.rejection_reason"] = (
            sync.rejection_reason if sync and sync.rejection_reason else "unclassified"
          )
      if (
        sync is not None
        and sync.request_token_key is not None
        and "inkcre.caldav.sync" in attrs
      ):
        attrs["inkcre.caldav.sync.request_token_key"] = sync.request_token_key
    if (
      response.status_code == 207
      and report is not None
      and report.find(f"{_DAV}prop/{_CALDAV}calendar-data") is not None
    ):
      versions, limited = _delivered_versions(response, script_name)
      attrs["inkcre.caldav.delivered_versions"] = versions
      attrs["inkcre.caldav.versions_limited"] = limited
  elif resource_request:
    version = _version(response.headers.get("etag", ""))
    if version is not None:
      attrs["inkcre.caldav.version"] = version
    expected = _version(request.headers.get("if-match", ""))
    if expected is not None:
      attrs["inkcre.caldav.if_match"] = expected
    if method == "PUT":
      if response.status_code in (412, 428):
        attrs["inkcre.caldav.conflict.condition"] = _put_condition(request)
      elif response.status_code in (201, 204):
        state = put_state.get()
        if state is not None and state.stored is not None:
          attrs["inkcre.caldav.put.etag_returned"] = "etag" in response.headers
          if version is None:
            attrs["inkcre.caldav.version"] = sha256(state.stored.encode()).hexdigest()
      attrs.update(_put_details(body, response.status_code, path_key))
  if sync is not None and sync.returned_tokens and response.status_code == 207:
    attrs["inkcre.caldav.sync.returned_tokens"] = [
      f"{path_key}:{token_key}" for path_key, token_key in sync.returned_tokens.items()
    ]
    if sync.returned_tokens_limited:
      attrs["inkcre.caldav.sync.returned_tokens_limited"] = True
  emit_event("caldav.exchange", attrs)
