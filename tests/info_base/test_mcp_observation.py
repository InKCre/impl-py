import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import fastapi
import httpx
from mcp_types import CallToolResult
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
import pytest

from app.business.sink.mcp_observation import ToolSummary, extension_reason, observe
from app.middleware import LoggingMiddleware
from app.observability import TelemetryMiddleware
from inkcre_core.libs.obsrv import database_traffic, telemetry
from inkcre_core.libs.obsrv.log_record import TRACE_ID
from inkcre_core.libs.obsrv.runtime import _METADATA

SENTINEL = "private-script-or-password"


@pytest.fixture
def events(monkeypatch):
  recorded = []

  def record(name, attributes, **kwargs):
    assert attributes.keys() <= _METADATA
    assert SENTINEL not in str(attributes)
    recorded.append(attributes)

  monkeypatch.setattr(telemetry, "record_event", record)
  monkeypatch.setattr(telemetry, "_current_runtime", lambda: telemetry._Runtime())
  return recorded


def _call(name, arguments, payload, *, failed=False, reason=None):
  attrs = {"inkcre.tool.id": name}
  with observe("mcp.tool", attrs) as operation:
    summary = ToolSummary(name, arguments, attrs)
    extension_reason(reason)
    summary.record(
      CallToolResult(content=[], structured_content=payload, is_error=failed), operation
    )


def test_batch_outcome_and_bounded_codes(events):
  label = {"method": "get_label", "result": {"error": SENTINEL}}
  _call("invoke_resolver_methods", {"calls": [label] * 38}, {"results": [label] * 38})
  assert events[-1]["inkcre.mcp.batch_size"] == events[-1]["inkcre.mcp.label_count"] == 38
  assert events[-1]["outcome"] == "success"
  bad = {
    "method": "search",
    "error": {"code": "authentication_failed", "message": SENTINEL},
  }
  other = {"method": SENTINEL, "error": {"code": SENTINEL}}
  hit = {"method": "search", "result": {"hits": [SENTINEL], "coverage": "partial"}}
  _call("invoke_resolver_methods", {}, {"results": [bad, hit, other, bad]})
  event = events[-1]
  assert event["outcome"] == "partial"
  assert event["inkcre.mcp.error_count"] == 3
  assert event["inkcre.mcp.failures"] == "source.authentication_failed=2,resolver.other=1"
  assert event["inkcre.mcp.source_count"] == 3
  assert event["inkcre.mcp.source_hit_count"] == event["inkcre.mcp.partial_count"] == 1
  _call("expand_entities", {"entities": [SENTINEL]}, {"results": [other]})
  assert events[-1]["outcome"] == "error"
  assert events[-1]["inkcre.mcp.batch_size"] == 1
  _call("resolver_methods", {"resolvers": [SENTINEL]}, {"results": [], "errors": [other]})
  assert events[-1]["outcome"] == "error"


def test_zero_hits_vs_degraded_and_failed_query(events):
  args = {"query": SENTINEL, "features": ["lexical", "semantic"]}
  payload = {"results": [], "errors": []}
  _call("query", args, payload)
  assert events[-1]["outcome"] == "success"
  payload["errors"].append({"feature": "semantic", "code": "unavailable"})
  _call("query", args, {**payload, "lexical_index_coverage": None})
  assert events[-1]["outcome"] == "partial"
  assert (
    events[-1]["inkcre.mcp.failures"] == "semantic.unavailable=1,coverage.unavailable=1"
  )
  payload["errors"].append({"feature": "lexical", "code": "failed"})
  _call("query", args, payload)
  assert events[-1]["outcome"] == "error"


def test_next_pages_are_counted_without_recording_cursors(events):
  paged = {"next_cursor": SENTINEL}
  _call(
    "query",
    {"query": SENTINEL, "features": ["lexical"]},
    {**paged, "results": [], "source_results": [paged, {"coverage": "partial"}]},
  )
  assert events[-1]["inkcre.mcp.next_page_count"] == 2
  assert events[-1]["inkcre.mcp.partial_count"] == 1
  _call("expand_entities", {}, {"results": [paged, {"next_cursor": None}]})
  assert events[-1]["inkcre.mcp.next_page_count"] == 1


def test_programs_do_not_expose_values_or_messages(events):
  args = {"script": SENTINEL}
  _call("query_extensions", args, {"value": {"error": SENTINEL, "results": [SENTINEL]}})
  assert events[-1]["outcome"] == "success"
  _call(
    "run_retrieval_program",
    args,
    {
      "diagnostics": [
        {
          "message": SENTINEL,
          "feature_error": {
            "feature": "semantic",
            "code": "unavailable",
            "message": SENTINEL,
          },
        }
      ],
      "value": SENTINEL,
    },
  )
  assert events[-1]["outcome"] == "partial"
  assert events[-1]["inkcre.mcp.stage"] == "semantic"
  assert events[-1]["inkcre.mcp.error_code"] == "unavailable"
  diagnostic = {"kind": "function_error", "message": SENTINEL}
  for reason in ("password_required", SENTINEL):
    _call("run_extension_action", args, diagnostic, failed=True, reason=reason)
    assert events[-1]["inkcre.mcp.stage"] == "extension"
    assert events[-1]["reason"] == ("other" if reason == SENTINEL else reason)
  _call(
    "run_retrieval_program", args, {"kind": "limit", "limit": "request_time"}, failed=True
  )
  assert events[-1]["reason"] == "request_time"
  assert events[-1]["inkcre.mcp.stage"] == "program"
  with pytest.raises(asyncio.CancelledError), observe("mcp.resource", {}):
    raise asyncio.CancelledError(SENTINEL)
  assert events[-1]["outcome"] == "cancelled"
  with pytest.raises(ValueError), observe("mcp.tool", {"inkcre.tool.id": "unknown"}):
    raise ValueError(SENTINEL)
  assert events[-1]["inkcre.mcp.error_code"] == "unknown_tool"


def test_overlapping_http_requests_share_trace_but_not_request_id(events, monkeypatch):
  provider = TracerProvider()
  runtime = telemetry._Runtime(tracer=provider.get_tracer("test"), database_received=Mock())
  monkeypatch.setattr(database_traffic, "sys", SimpleNamespace(platform="linux"))
  monkeypatch.setattr(database_traffic, "_current_runtime", lambda: runtime)
  monkeypatch.setattr(database_traffic, "_bytes_received", lambda conn: conn.size)
  monkeypatch.setattr(telemetry, "_current_runtime", lambda: runtime)
  app = fastapi.FastAPI()
  app.add_middleware(LoggingMiddleware)
  app.add_middleware(TelemetryMiddleware)
  trace_id = "1234567890abcdef" * 2
  parent = TRACE_ID.get()

  @app.post("/sinks/{sink}/mcp")
  async def endpoint(sink: int) -> fastapi.Response:
    with database_traffic.observe_direct_connection(Mock(size=7)):
      await asyncio.sleep(0)
    if sink != 1:
      return fastapi.Response(status_code=sink)
    with (
      observe("mcp.tool", {}),
      database_traffic.database_function("notes_texts"),
      database_traffic.observe_direct_connection(Mock(size=13)),
    ):
      await asyncio.sleep(0)
      assert trace.get_current_span().get_span_context().trace_id == int(trace_id, 16)
    return fastapi.Response(status_code=200)

  async def run():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app),
      base_url="http://localhost",
      headers={"traceparent": f"00-{trace_id}-0123456789abcdef-01", "X-trace-ID": SENTINEL},
    ) as client:
      replies = await asyncio.gather(
        *(client.post(f"/sinks/{n}/mcp") for n in (1, 1, 401, 415))
      )
      assert TRACE_ID.get() == parent
      assert telemetry.HTTP_REQUEST_ID.get() is None
      ids = [r.headers["X-trace-ID"] for r in replies]
      assert len(set(ids)) == 4
      for request_id in ids[:2]:
        assert sorted(
          e["inkcre.operation"] for e in events if e["inkcre.request.id"] == request_id
        ) == ["http.server", "mcp.tool"]
        entries = {
          e["inkcre.operation"]: e for e in events if e["inkcre.request.id"] == request_id
        }
        assert entries["http.server"]["inkcre.database.received_bytes"] == 20
        assert entries["mcp.tool"]["inkcre.database.received_bytes"] == 13
        assert entries["mcp.tool"]["inkcre.database.functions"] == "notes_texts=1/13"
      for request_id, stage in zip(ids[2:], ("authentication", "transport"), strict=True):
        (event,) = [e for e in events if e["inkcre.request.id"] == request_id]
        assert event["inkcre.database.received_bytes"] == 7
        assert event["inkcre.mcp.stage"] == stage and event["outcome"] == "error"

  try:
    asyncio.run(run())
  finally:
    provider.shutdown()


def test_sdk_transport_rejections_are_distinct_and_private(events, async_runner):
  from mcp.server import MCPServer
  from mcp.server.transport_security import TransportSecuritySettings

  async def run():
    server = MCPServer(name="diagnostics")
    child = server.streamable_http_app(
      streamable_http_path="/mcp",
      json_response=True,
      stateless_http=True,
      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app = fastapi.FastAPI()
    app.mount("/sinks/1", child)
    app.add_middleware(LoggingMiddleware)
    app.add_middleware(TelemetryMiddleware)
    url = "/sinks/1/mcp"
    headers = {
      "X-InKCre-MCP-Client": "tunnel_discovery",
      "Content-Type": "application/json",
    }
    async with (
      server.session_manager.run(),
      httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost", headers=headers
      ) as client,
    ):

      def check(response, status, code):
        assert response.status_code == status
        event = events[-1]
        assert event["inkcre.request.id"] == response.headers["X-trace-ID"]
        assert event["inkcre.mcp.error_code"] == code
        assert event["outcome"] == "error"

      check(
        await client.get(url, headers={"Accept": "application/json"}), 406, "accept_sse"
      )
      assert events[-1]["inkcre.mcp.client"] == "tunnel_discovery"
      check(
        await client.post(url, headers={"Accept": "text/event-stream"}, json={}),
        406,
        "accept_json",
      )
      check(
        await client.post(url, headers={"Content-Type": "text/plain"}, content=SENTINEL),
        400,
        "invalid_content_type",
      )
      check(await client.post(url, content=b"{"), 400, "parse_error")
      check(await client.post(url, json={"id": SENTINEL}), 400, "invalid_params")
      check(await client.put(url), 405, "method_not_allowed")
      req = {"method": "ping", "jsonrpc": "2.0", "id": SENTINEL}
      response = await client.post(url, headers={"X-InKCre-MCP-Client": SENTINEL}, json=req)
      assert response.status_code == 200 and response.json()["id"] == SENTINEL
      assert events[-1]["inkcre.mcp.method"] == "ping"
      assert events[-1]["inkcre.mcp.client"] == "unmarked"
      assert events[-1]["outcome"] == "success"
      check(
        await client.post(url, json={**req, "method": SENTINEL}), 200, "method_not_found"
      )
      assert events[-1]["inkcre.mcp.method"] == "other"

  async_runner.run(run())


def test_transport_forwards_fragmented_frames_and_ignores_oversize(events, async_runner):
  from app.observability import TelemetryMiddleware

  async def run():
    chunks = []

    async def app(scope, receive, send):
      await send(
        {
          "type": "http.response.start",
          "status": 400,
          "headers": [(b"content-type", b"application/json")],
        }
      )
      while True:
        message = await receive()
        await send({**message, "type": "http.response.body"})
        if not message.get("more_body"):
          return

    async def receive():
      data = chunks.pop(0)
      return {"type": "http.request", "body": data, "more_body": bool(chunks)}

    forwarded = []

    async def send(message):
      if "body" in message:
        forwarded.append(message["body"])

    for size in (30, 10000):
      frames = [
        b'{"jsonrpc":"2.0","method":"ping",',
        b'"error":{"code":-32700,"message":"',
        b"x" * size,
        b'"}}',
      ]
      chunks.extend(frames)
      forwarded.clear()
      await TelemetryMiddleware(app)(
        {
          "type": "http",
          "path": "/sinks/1/mcp",
          "method": "POST",
          "headers": [(b"content-type", b"application/json")],
        },
        receive,
        send,
      )
      assert forwarded == frames
      assert events[-1]["inkcre.mcp.error_code"] == (
        "parse_error" if size == 30 else "bad_request"
      )

  async_runner.run(run())
