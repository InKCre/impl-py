from gzip import compress

from fastapi import Request, Response

from extensions.caldav import sync_observation as obs
from extensions.caldav.graph import SYNC_PREFIX
from extensions.caldav.storage import SyncState, sync_state


_VERSION = "a" * 64
_RESOURCE = "inkcre/tasks/记录.ics"
_MULTIGET = bytearray(
  b'<c:calendar-multiget xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:d="DAV:">'
  b"<d:prop><d:getetag/><c:calendar-data/></d:prop></c:calendar-multiget>"
)


def _request(method: str, agent: bytes) -> Request:
  return Request({"type": "http", "method": method, "headers": [(b"user-agent", agent)]})


def _multistatus() -> bytes:
  return f"""<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:response><d:href>/caldav/inkcre/tasks/%E8%AE%B0%E5%BD%95.ics</d:href>
    <d:propstat><d:prop><d:getetag>"{_VERSION}"</d:getetag>
    <c:calendar-data>SUMMARY:私人正文</c:calendar-data></d:prop>
    <d:status>HTTP/1.1 200 OK</d:status></d:propstat>
  </d:response>
  <d:response><d:href>/caldav/inkcre/tasks/other.ics</d:href>
    <d:propstat><d:prop><d:getetag>"{_VERSION}"</d:getetag></d:prop>
    <d:status>HTTP/1.1 200 OK</d:status></d:propstat>
  </d:response></d:multistatus>""".encode()


def test_write_matches_delivered_version_in_compressed_report(monkeypatch):
  events = []
  monkeypatch.setattr(obs, "current_observability", lambda: object())
  monkeypatch.setattr(obs, "emit_event", lambda name, attrs: events.append((name, attrs)))

  obs.observe_exchange(
    _request("PUT", b"dataaccessd/private"),
    _RESOURCE,
    "/caldav",
    bytearray(b"private task"),
    Response(status_code=204, headers={"ETag": f'"{_VERSION}"'}),
  )
  obs.observe_exchange(
    _request("REPORT", b"DAVx5/private"),
    "inkcre/tasks/",
    "/caldav",
    _MULTIGET,
    Response(compress(_multistatus()), 207, {"Content-Encoding": "gzip"}),
  )

  assert [name for name, _ in events] == ["caldav.exchange", "caldav.exchange"]
  written, delivered = (attributes for _, attributes in events)
  assert written["inkcre.caldav.client"] == "apple-dav"
  assert delivered["inkcre.caldav.client"] == "davx5"
  assert delivered["inkcre.caldav.report"] == "calendar-multiget"
  assert delivered["inkcre.caldav.delivered_versions"] == [
    f"{written['inkcre.caldav.path_key']}:{written['inkcre.caldav.version']}"
  ]
  assert "私人正文" not in repr(events)
  assert "记录.ics" not in repr(events)
  assert "private" not in repr(events)


def test_oversized_report_preserves_status_and_marks_version_coverage(monkeypatch):
  events = []
  monkeypatch.setattr(obs, "current_observability", lambda: object())
  monkeypatch.setattr(obs, "emit_event", lambda _, attrs: events.append(attrs))
  response = Response(compress(_multistatus()), 207, {"Content-Encoding": "gzip"})
  monkeypatch.setattr(obs, "_MAX_XML", len(response.body) + 1)

  obs.observe_exchange(
    _request("REPORT", b"DAVx5"), "inkcre/tasks", "/caldav", _MULTIGET, response
  )

  assert events[0]["http.response.status_code"] == 207
  assert events[0]["inkcre.caldav.versions_limited"] is True
  assert events[0]["inkcre.caldav.delivered_versions"] == []


def test_sync_reports_distinguish_token_rejection_from_other_denials(monkeypatch):
  events = []
  monkeypatch.setattr(obs, "current_observability", lambda: object())
  monkeypatch.setattr(obs, "emit_event", lambda _, attrs: events.append(attrs))

  def observe(token: str, response: Response):
    body = (
      '<D:sync-collection xmlns:D="DAV:">'
      f"<D:sync-token>{token}</D:sync-token></D:sync-collection>"
    )
    obs.observe_exchange(
      _request("REPORT", b"dataaccessd"),
      "inkcre/tasks",
      "/caldav",
      bytearray(body.encode()),
      response,
    )
    return events[-1].get("inkcre.caldav.sync")

  rejection = b'<D:error xmlns:D="DAV:"><D:valid-sync-token/></D:error>'
  denied = Response(compress(rejection), 403, {"Content-Encoding": "gzip"})
  assert observe("private", denied) == "invalid-token"
  assert events[-1]["inkcre.caldav.sync.rejection_reason"] == "unclassified"
  assert observe("private", Response("Forbidden", 403)) is None
  assert "inkcre.caldav.sync.rejection_reason" not in events[-1]
  assert observe("", Response(status_code=207)) == "initial"
  assert observe("  \n\t", Response(status_code=207)) == "initial"
  assert observe("private", Response(status_code=207)) == "incremental"
  assert "private" not in repr(events)


def test_discovery_observes_only_successful_responses_and_bounds_metadata(monkeypatch):
  events = []
  monkeypatch.setattr(obs, "current_observability", lambda: object())
  monkeypatch.setattr(obs, "emit_event", lambda _, attrs: events.append(attrs))
  state = SyncState()

  def observe(status: int) -> None:
    obs.observe_exchange(
      _request("PROPFIND", b"dataaccessd"),
      "inkcre",
      "/caldav",
      bytearray(),
      Response(status_code=status),
    )

  context = sync_state.set(state)
  try:
    observe(207)
    assert not events

    for index in range(33):
      state.record_token(f"inkcre/collection-{index}", SYNC_PREFIX + f"{index:064x}")
    observe(403)
    assert not events

    observe(207)
    assert len(events) == 1
    event = events[0]
    assert len(event["inkcre.caldav.sync.returned_tokens"]) == 32
    assert event["inkcre.caldav.sync.returned_tokens_limited"] is True
    assert "collection-" not in repr(event)
    assert SYNC_PREFIX not in repr(event)
  finally:
    sync_state.reset(context)


def test_conflict_key_accepts_only_the_expected_public_key():
  import pytest
  from joserfc.jwk import ECKey
  from pydantic import ValidationError
  from extensions.caldav.config import CalDAVConfig

  key = ECKey.generate_key("P-256")
  pem = key.as_pem().decode()
  assert CalDAVConfig().conflict_public_key is None
  assert CalDAVConfig(conflict_public_key=pem).conflict_public_key == pem
  for invalid in (
    key.as_pem(private=True).decode(),
    ECKey.generate_key("P-384").as_pem().decode(),
    pem + "private",
    "not a key",
  ):
    with pytest.raises(ValidationError):
      CalDAVConfig(conflict_public_key=invalid)
