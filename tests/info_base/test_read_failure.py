"""Only bounded reason codes may cross the indexing and MCP boundaries."""

import socket
import ssl
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from app.business.sink.system_resources import _diagnostics
from inkcre_core.business.info_base.read_failure import (
  read_failure_reason,
  report_read_failure,
)
from inkcre_core.libs.obsrv import runtime
from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID
from inkcre_core.business.info_base.resolver import ResolverContentError
from inkcre_core.business.info_base.storage import StorageContentTooLargeError
from inkcre_core.business.info_base.storage.remote import (
  RemoteObjectNotFound,
  StorageRequestError,
)

PRIVATE = "https://private.example/secret?signature=abc"


@pytest.mark.parametrize(
  ("error", "reason"),
  [
    (
      aiohttp.ClientResponseError(
        cast(aiohttp.RequestInfo, None), (), status=401, message=PRIVATE
      ),
      "http_401",
    ),
    (StorageRequestError("GET", 403), "http_403"),
    (RemoteObjectNotFound(PRIVATE), "http_404"),
    (StorageRequestError("GET", 503), "http_503"),
    (aiohttp.TooManyRedirects(cast(aiohttp.RequestInfo, None), ()), "source_redirect"),
    (aiohttp.ClientPayloadError(PRIVATE), "source_payload"),
    (aiohttp.InvalidURL(PRIVATE), "source_invalid_url"),
    (aiohttp.SocketTimeoutError(PRIVATE), "source_timeout"),
    (socket.gaierror(PRIVATE), "source_dns"),
    (ssl.SSLError(PRIVATE), "source_tls"),
    (aiohttp.ServerDisconnectedError(PRIVATE), "source_connection"),
    (PermissionError(PRIVATE), "source_permission"),
    (StorageContentTooLargeError(PRIVATE), "source_too_large"),
    (ResolverContentError("test", PRIVATE), "source_invalid_content"),
    (ValueError(PRIVATE), "source_failed"),
  ],
)
def test_read_failure_code_survives_lexical_mcp_redaction(error, reason):
  code = read_failure_reason(error)
  assert code == reason
  entry = {"block": 123, "outcome": "failed", "reason": code}
  assert _diagnostics([entry], lexical=True) == [entry]


@pytest.mark.parametrize(
  "reason",
  ["http_401?signature=abc", "http_403\n", "http_999", "source_password", [], None],
)
def test_lexical_job_does_not_echo_arbitrary_input(reason):
  entry = {"block": 123, "outcome": "failed", "reason": reason}
  assert _diagnostics([entry], lexical=True)[0]["reason"] == "projection_failed"


@pytest.mark.parametrize("logging_enabled", [False, True])
def test_read_failure_reaches_content_free_backend(
  async_runner, monkeypatch, logging_enabled
):
  async def scenario():
    backend = MagicMock(write=AsyncMock(), aclose=AsyncMock())
    sink = runtime.ObservationRuntime(backend, selected="loki", peer_id="peer")
    monkeypatch.setattr(runtime, "current_observability", lambda: sink)
    sink.start()
    token = ENABLE_LOG_BACKEND.set(logging_enabled)
    trace = TRACE_ID.set("job.123" if logging_enabled else "interactive")
    try:
      error = aiohttp.ClientResponseError(
        cast(aiohttp.RequestInfo, None), (), status=429, message=PRIVATE
      )
      report_read_failure("media.read", error, entity=("block", 42), profile=7)
    finally:
      TRACE_ID.reset(trace)
      ENABLE_LOG_BACKEND.reset(token)
      await sink.aclose()
    backend.write.assert_awaited_once()
    (event,) = backend.write.call_args.args[0]
    assert event.kind == "event" and event.event_name == "source.read_failed"
    assert event.trace_id == ("job.123" if logging_enabled else "interactive")
    assert event.attributes == {
      "inkcre.peer.id": "peer",
      "operation": "media.read",
      "outcome": "error",
      "reason": "http_429",
      "error.type": "ClientResponseError",
      "inkcre.block.id": 42,
      "inkcre.retrieval.profile": 7,
      "http.response.status_code": 429,
    }
    assert PRIVATE not in event.model_dump_json()

  async_runner.run(scenario())
