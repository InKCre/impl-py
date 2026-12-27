"""Selected-backend semantics without databases, network or application startup."""

from datetime import datetime, timedelta, timezone
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import fastapi
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import delete

from inkcre_core import Core, current_core
from inkcre_core.libs.obsrv.backends import (
  LokiBackend,
  PostgreSQLBackend,
  ObservabilityUnavailable,
)
from inkcre_core.libs.obsrv.log_record import LogModel
from inkcre_core.libs.obsrv.records import (
  ObservationQuery,
  ObservationRecord,
  ObservationRequest,
)
from inkcre_core.libs.obsrv.runtime import ObservationRuntime
from inkcre_core.libs.obsrv.telemetry import emit_event, operation, record_ai_usage


NOW = datetime(2026, 11, 4, 1, 2, 3, 123456, tzinfo=timezone.utc)


def test_record_and_query_reject_unbounded_or_ambiguous_input():
  with pytest.raises(ValueError):
    ObservationRecord(body="x", attributes={"nested": {"content": "x"}})
  with pytest.raises(ValueError):
    ObservationQuery(since=NOW, until=NOW - timedelta(seconds=1))
  with pytest.raises(ValueError):
    ObservationQuery(since=NOW, until=NOW + timedelta(days=32))
  with pytest.raises(ValueError):
    ObservationRequest(
      action="ingest", query=ObservationQuery(since=NOW, until=NOW + timedelta(seconds=1))
    )


def test_loki_roundtrip_encodes_filters_and_does_not_leak_auth(async_runner):
  requests = []
  record = ObservationRecord(
    timestamp=NOW,
    kind="event",
    event_name="job.closed",
    body="job.closed",
    trace_id="job.12",
    attributes={"inkcre.job.id": 12},
  )
  line = None

  def handle(request):
    nonlocal line
    requests.append(request)
    if request.method == "POST":
      stream = json.loads(request.content)["streams"][0]
      assert stream["stream"] == {"service_name": "inkcre", "deployment_id": "deployment"}
      assert stream["values"][0][0] == "1793754123123456000"
      line = stream["values"][0][1]
      return httpx.Response(204)
    assert line is not None
    query = request.url.params["query"]
    assert 'job = "12" or trace = "job.12"' in query
    assert "severity >= 9" in query
    assert 'kind = "event"' in query
    assert "\\\\." in query
    assert request.url.params["limit"] == "2"
    return httpx.Response(
      200,
      json={
        "status": "success",
        "data": {
          "resultType": "streams",
          "result": [
            {"values": [["1793754123123456000", line], ["1793754123123455999", line]]}
          ],
        },
      },
    )

  async def scenario():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      backend = LokiBackend(
        url="https://logs.example", deployment_id="deployment", client=client
      )
      await backend.write([record])
      page = await backend.query(
        ObservationQuery(
          since=NOW - timedelta(seconds=1),
          until=NOW + timedelta(seconds=1),
          limit=1,
          kind="event",
          severity_min=9,
          job_id=12,
          text='a.b\n" | logfmt',
        )
      )
      assert page.records == [record]
      assert page.truncated and page.backend == "loki"
      await backend.aclose()
      assert not client.is_closed

  async_runner.run(scenario())


def test_external_failure_is_not_empty_or_a_database_fallback(async_runner):
  async def scenario():
    async with httpx.AsyncClient(
      transport=httpx.MockTransport(lambda _: httpx.Response(500, text="private token"))
    ) as client:
      backend = LokiBackend(
        url="https://logs.example", deployment_id="deployment", client=client
      )
      runtime = ObservationRuntime(backend, selected="loki", peer_id="peer")
      runtime.start()
      assert runtime.emit(
        ObservationRecord(
          body="secret content", attributes={"query": "private", "inkcre.job.id": 12}
        )
      )
      with pytest.raises(ObservabilityUnavailable, match="query failed") as error:
        await runtime.query(ObservationQuery(since=NOW, until=NOW + timedelta(seconds=1)))
      assert "private" not in str(error.value)
      await runtime.aclose()
      assert runtime.dropped == 1
      assert runtime.status().backend == "loki"

  async_runner.run(scenario())


def test_metadata_and_instance_lifetimes_do_not_need_otlp(async_runner, monkeypatch):
  from inkcre_core.libs.obsrv import telemetry

  monkeypatch.setattr(telemetry, "_current_runtime", lambda: None)
  caldav_metadata = {
    "inkcre.caldav.cache_hits": 17,
    "inkcre.caldav.cache_misses": 2,
    "inkcre.caldav.sync": "incremental",
    "inkcre.caldav.sync.request_token_key": "b" * 24,
    "inkcre.caldav.sync.rejection_reason": "revision-rejected",
    "inkcre.caldav.sync.returned_tokens": [f"{'a' * 24}:{'b' * 24}"],
    "inkcre.caldav.sync.returned_tokens_limited": True,
    "inkcre.caldav.delivered_versions": ["path-hash:version"],
    "inkcre.caldav.put.changed_fields": ["alarm"],
    "inkcre.caldav.put.etag_returned": False,
    "inkcre.caldav.conflict.request_version": "f" * 64,
    "inkcre.caldav.conflict.schedule_fields": ["due"],
    "inkcre.caldav.conflict.description_change": "edited",
    "inkcre.caldav.conflict.current_completed_at": "2026-10-21T01:00:00+00:00",
    "inkcre.caldav.conflict.snapshot": "encrypted",
    "inkcre.caldav.conflict.jwe": ["a" * 1024, "b"],
    "inkcre.caldav.conflict.condition": "version",
    "inkcre.caldav.conflict.current_version": "a" * 64,
    "inkcre.caldav.conflict.current_completed": False,
    "inkcre.caldav.conflict.request_completed": True,
    "inkcre.caldav.conflict.request_completed_at": "2026-10-21T02:00:00+00:00",
    "inkcre.caldav.conflict.differing_fields": ["completion"],
  }

  async def scenario():
    first = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
    second = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
    backends = [MagicMock(write=AsyncMock(), aclose=AsyncMock()) for _ in range(2)]
    for core, backend in zip((first, second), backends):
      core.observability = ObservationRuntime(
        backend, selected="loki", peer_id=str(core.options.peer_id)
      )
      core.observability.start()
    assert first.observability is not None
    assert second.observability is not None
    with first.bind():
      emit_event("job.started", {"inkcre.job.id": 12})
      with operation("job.execute", attributes={"inkcre.job.id": 12}):
        record_ai_usage("chat", 0, None)
      first.observability.emit(
        ObservationRecord(body="secret prompt", attributes={"query": "private"})
      )
      with second.bind():
        emit_event("job.started", {"inkcre.job.id": 24})
        emit_event(
          "caldav.exchange",
          {**caldav_metadata, "calendar-data": "private"},
        )
    await first.aclose()
    first_records = backends[0].write.call_args.args[0]
    assert [record.event_name for record in first_records] == [
      "job.started",
      "ai.usage",
      "job.execute",
      None,
    ]
    assert first_records[1].attributes["input_tokens"] == 0
    assert "output_tokens" not in first_records[1].attributes
    assert first_records[2].attributes["duration_ms"] >= 0
    assert first_records[3].body == "application.log"
    assert "query" not in first_records[3].attributes
    assert second.observability.status().recording
    await second.aclose()
    assert backends[1].write.call_args.args[0][0].attributes["inkcre.job.id"] == 24
    caldav = backends[1].write.call_args.args[0][1]
    assert {key: caldav.attributes[key] for key in caldav_metadata} == caldav_metadata
    assert "calendar-data" not in caldav.attributes

  async_runner.run(scenario())


@pytest.mark.database
def test_postgresql_preserves_legacy_job_association_and_filters_before_limit(async_runner):
  job = (uuid.uuid4().int % 10**12) + 1
  trace = f"job.{job}"
  marker = f"observability-{uuid.uuid4().hex}"
  historical_attributes = {"legacy": {"nested": True}}

  async def scenario():
    sessions = current_core().sessions
    backend = PostgreSQLBackend(sessions)
    async with sessions.begin() as session:
      legacy = LogModel(
        timestamp=NOW,
        severity_number=17,
        severity_text="ERROR",
        body=f"{marker} 100% transferred",
        trace_id=trace,
        attributes=historical_attributes,
      )
      session.add(legacy)
      await session.flush()
      legacy_id = legacy.id
    try:
      await backend.write(
        [
          ObservationRecord(
            timestamp=NOW + timedelta(microseconds=offset),
            severity_number=severity,
            body=f"{marker} {body}",
            trace_id=marker,
            attributes={"inkcre.job.id": candidate_job},
          )
          for offset, (candidate_job, body, severity) in enumerate(
            (
              (job + 1, "100% wrong job", 17),
              (job, "1000 wrong text", 17),
              (job, "100% wrong severity", 9),
            ),
            start=1,
          )
        ]
      )
      page = await backend.query(
        ObservationQuery(
          since=NOW - timedelta(seconds=1),
          until=NOW + timedelta(seconds=1),
          job_id=job,
          text=f"{marker} 100%",
          severity_min=13,
          limit=1,
        )
      )
      assert [(row.id, row.body) for row in page.records] == [
        (f"pg.{legacy_id}", f"{marker} 100% transferred")
      ]
      assert not page.truncated
      record = page.records[0]
      assert record.kind == "log" and record.event_name is None
      assert record.attributes == historical_attributes
    finally:
      from sqlmodel import col

      async with sessions.begin() as session:
        await session.execute(
          delete(LogModel).where(col(LogModel.trace_id).in_((trace, marker)))
        )

  async_runner.run(scenario())


def test_route_refuses_stale_backend_and_hides_invalid_body(async_runner):
  from app.core import CoreMiddleware
  from app.routes.observability import ROUTER

  core = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
  core.observability = ObservationRuntime(None, selected="postgresql", peer_id="peer")
  app = fastapi.FastAPI()
  app.add_middleware(CoreMiddleware, core=core)
  app.include_router(ROUTER)
  with TestClient(app) as client:
    response = client.post(
      "/observability", json={"action": "ingest", "records": [], "expected_backend": "loki"}
    )
    assert response.status_code == 409
    response = client.post("/observability", json={"action": "bad-secret"})
    assert response.status_code == 422 and "bad-secret" not in response.text
    response = client.post("/observability", content=b"x" * (256 * 1024 + 1))
    assert response.status_code == 413
  async_runner.run(core.aclose())


def test_failed_metadata_and_malformed_logging_keep_business_semantics(
  async_runner, monkeypatch
):
  import logging
  from inkcre_core.libs.obsrv import telemetry
  from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND
  from inkcre_core.libs.obsrv.runtime import ObservationLogHandler

  monkeypatch.setattr(telemetry, "_current_runtime", lambda: None)

  async def scenario():
    core = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
    backend = MagicMock(write=AsyncMock(), aclose=AsyncMock())
    runtime = ObservationRuntime(backend, selected="postgresql", peer_id="peer")
    core.observability = runtime
    runtime.start()
    with core.bind():
      emit_event("job.closed", {"inkcre.job.id": 12, "inkcre.job.status": "failed"})
      with pytest.raises(RuntimeError, match="business error"):
        with operation("test.operation"):
          raise RuntimeError("business error")
      token = ENABLE_LOG_BACKEND.set(True)
      try:
        ObservationLogHandler().emit(
          logging.LogRecord("inkcre", 20, "", 1, "%d", ("invalid",), None)
        )
        ObservationLogHandler().emit(
          logging.LogRecord("inkcre", 20, "", 1, "x" * 8193, (), None)
        )
        nested = logging.LogRecord("inkcre", 20, "", 1, "fixed", (), None)
        nested.extra_payload = {"unexpected": "nested"}
        ObservationLogHandler().emit(nested)
      finally:
        ENABLE_LOG_BACKEND.reset(token)
    await core.aclose()
    records = backend.write.call_args.args[0]
    assert len(records) == 2
    assert all(record.severity_number == 17 for record in records)
    assert runtime.dropped == 3

  async_runner.run(scenario())


def test_public_selector_is_authority_and_failed_external_config_never_defaults(
  async_runner, monkeypatch
):
  from app import observability
  from inkcre_core.schemas.observability import ObservabilityBackendConfig

  monkeypatch.setattr(observability.settings.obsrv, "telemetry_enabled", False)
  monkeypatch.setattr(observability.settings.obsrv, "loki_url", None)

  async def scenario():
    core = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
    with core.bind():
      get = AsyncMock(return_value=None)
      monkeypatch.setattr(observability.DeploymentConfigService, "get", get)
      await observability.initialize_telemetry()
      assert core.observability is not None
      assert core.observability.selected == "postgresql"
      assert isinstance(core.observability.backend, PostgreSQLBackend)
      get.assert_awaited_once_with("inkcre.observability.backend")
      get.side_effect = [ObservabilityBackendConfig(backend="loki"), None]
      await observability.initialize_telemetry()
      assert core.observability.selected == "loki"
      assert core.observability.backend is None
      assert not core.observability.status().recording
      get.side_effect = RuntimeError("secret configuration response")
      await observability.initialize_telemetry()
      assert core.observability.backend is None
      assert "secret" not in (core.observability.error or "")
    await core.aclose()

  async_runner.run(scenario())


def test_optional_otlp_connection_belongs_to_bound_core(async_runner):
  from inkcre_core.libs.obsrv.telemetry import _Runtime, get_export_connection

  first = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
  second = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
  first.telemetry = _Runtime(connections={"logs": ("https://first.invalid", {}, 1)})
  second.telemetry = _Runtime(connections={"logs": ("https://second.invalid", {}, 1)})

  async def scenario():
    with first.bind():
      connection = get_export_connection("logs")
      assert connection is not None and connection[0] == "https://first.invalid"
      with second.bind():
        connection = get_export_connection("logs")
        assert connection is not None and connection[0] == "https://second.invalid"
    await first.aclose()
    assert first.telemetry is None
    assert second.telemetry is not None
    await second.aclose()

  async_runner.run(scenario())


def test_capability_bounds_slow_body_and_concurrent_requests(async_runner, monkeypatch):
  import asyncio
  from app.routes import observability

  core = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
  runtime = ObservationRuntime(None, selected="postgresql", peer_id="peer")
  core.observability = runtime
  original_timeout = asyncio.timeout
  monkeypatch.setattr(
    observability, "asyncio", SimpleNamespace(timeout=lambda _: original_timeout(0.001))
  )

  async def receive():
    await asyncio.Event().wait()
    return {"type": "http.request", "body": b"", "more_body": False}

  async def scenario():
    with core.bind():
      request = fastapi.Request({"type": "http"}, receive=receive)
      runtime.requests_in_flight = 4
      with pytest.raises(fastapi.HTTPException) as capacity:
        await observability.observability(request)
      assert capacity.value.status_code == 429
      runtime.requests_in_flight = 0
      with pytest.raises(fastapi.HTTPException) as timeout:
        await observability.observability(request)
      assert timeout.value.status_code == 408
      assert runtime.requests_in_flight == 0
    await core.aclose()

  async_runner.run(scenario())


@pytest.mark.parametrize("privacy", [True, False])
def test_caldav_conflict_content_exception_is_scoped_to_the_selected_event(
  async_runner, privacy
):
  from inkcre_core.libs.obsrv.setting import ObsrvSetting

  async def scenario():
    backend = MagicMock(write=AsyncMock(), aclose=AsyncMock())
    runtime = ObservationRuntime(backend, selected="loki", peer_id="peer")
    assert runtime.caldav_conflict_privacy and ObsrvSetting().caldav_conflict_privacy
    runtime.caldav_conflict_privacy = privacy
    runtime.start()
    field = "inkcre.caldav.conflict.plaintext"
    for event in ("caldav.conflict", "caldav.exchange"):
      assert runtime.emit(
        ObservationRecord(
          kind="event",
          event_name=event,
          body="private",
          attributes={field: ["pair"], "other": "private"},
        )
      )
    await runtime.aclose()
    conflict, exchange = backend.write.call_args.args[0]
    assert (field in conflict.attributes) is not privacy
    assert field not in exchange.attributes
    assert "private" not in repr([conflict, exchange])

  async_runner.run(scenario())


def test_loki_pages_resolve_timestamp_ties_across_unordered_streams(async_runner):
  from inkcre_core.libs.obsrv.records import nanoseconds

  now = nanoseconds(NOW)
  values = [
    (
      stamp,
      json.dumps(
        {
          "record": ObservationRecord(timestamp=NOW, id=str(id_), body="x").model_dump(
            mode="json"
          )
        }
      ),
    )
    for id_, stamp in enumerate([now + 1, *([now] * 7), now - 1, now - 2])
  ]
  requests = []

  def handle(request):
    params = request.url.params
    end = int(params["end"])
    limit = int(params["limit"])
    rows = [row for row in values if row[0] < end][:limit]
    requests.append((end, limit))
    streams = [{"values": [[str(stamp), line]]} for stamp, line in rows]
    if len(requests) % 2 == 1:
      streams.reverse()
    return httpx.Response(
      200, json={"status": "success", "data": {"resultType": "streams", "result": streams}}
    )

  async def scenario():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      backend = LokiBackend(
        url="https://logs.example", deployment_id="deployment", client=client
      )
      position = None
      ids = []
      while True:
        result = await backend.query(
          ObservationQuery(
            since=NOW - timedelta(seconds=1),
            until=NOW + timedelta(microseconds=1),
            limit=3,
            cursor=position,
          )
        )
        ids.extend(row.id for row in result.records)
        assert len(ids) <= len(values)
        assert result.truncated == bool(result.next_cursor)
        position = result.next_cursor
        if position is None:
          break
      assert ids == ["0", "7", "6", "5", "4", "3", "2", "1", "8", "9"]
      assert requests[0] == (now + 1000, 4)
      assert requests[-1][0] == now - 1

  async_runner.run(scenario())


@pytest.mark.database
def test_postgresql_observation_cursor_uses_both_sort_keys(async_runner):
  from sqlmodel import col

  marker = uuid.uuid4().hex

  async def scenario():
    sessions = current_core().sessions
    backend = PostgreSQLBackend(sessions)

    def event(index):
      return ObservationRecord(timestamp=NOW, trace_id=marker, body=str(index))

    try:
      await backend.write([event(i) for i in range(9)])
      args = {
        "since": NOW - timedelta(seconds=1),
        "until": NOW + timedelta(seconds=1),
        "trace_id": marker,
        "limit": 3,
      }
      first = await backend.query(ObservationQuery(**args))
      await backend.write([event(9)])
      assert first.next_cursor
      second = await backend.query(ObservationQuery(**args, cursor=first.next_cursor))
      assert second.next_cursor
      last = await backend.query(ObservationQuery(**args, cursor=second.next_cursor))
      assert not last.next_cursor and not last.truncated
      assert [row.body for page in (first, second, last) for row in page.records] == list(
        "876543210"
      )
    finally:
      async with sessions.begin() as session:
        await session.execute(delete(LogModel).where(col(LogModel.trace_id) == marker))

  async_runner.run(scenario())


def test_large_loki_responses_retry_a_smaller_resumable_page(async_runner, monkeypatch):
  from inkcre_core.libs.obsrv.backends import _PageTooLarge
  from inkcre_core.libs.obsrv.records import nanoseconds

  async def scenario():
    async with httpx.AsyncClient() as client:
      backend = LokiBackend(
        url="https://logs.example", deployment_id="deployment", client=client
      )

      async def fetch(selector, start, end, limit):
        if limit > 3:
          raise _PageTooLarge()
        return [
          (end - i, ObservationRecord(timestamp=NOW, body="x")) for i in range(1, limit + 1)
        ]

      monkeypatch.setattr(backend, "_range", fetch)
      page = await backend.query(
        ObservationQuery(since=NOW - timedelta(seconds=1), until=NOW, limit=4)
      )
      assert page.truncated and len(page.records) == 2
      assert page.next_cursor and page.next_cursor.backend == "loki"
      assert page.next_cursor.timestamp_ns == str(nanoseconds(NOW) - 2)

  async_runner.run(scenario())
