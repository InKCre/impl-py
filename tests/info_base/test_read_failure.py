"""Only bounded reason codes may cross the indexing and MCP boundaries."""

import logging
import socket
import ssl
from typing import cast

import aiohttp
import pytest

from app.business.sink.system_resources import _diagnostics
from inkcre_core.business.info_base.read_failure import (
  read_failure_reason,
  report_read_failure,
)
from inkcre_core.libs.obsrv.log_record import adapt_log_record
from inkcre_core.libs.obsrv.runtime import _METADATA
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


def test_diagnostic_metadata_survives_content_free_export(caplog):
  log = logging.Logger("diagnostics")
  log.addHandler(caplog.handler)
  error = aiohttp.ClientResponseError(
    cast(aiohttp.RequestInfo, None), (), status=429, message=PRIVATE
  )
  report_read_failure(log, "media.read", error, entity=("block", 42), profile=7)
  (record,) = caplog.records
  event = adapt_log_record(record)
  assert event.attributes.keys() <= _METADATA
  assert event.attributes == {
    "operation": "media.read",
    "reason": "http_429",
    "error.type": "ClientResponseError",
    "inkcre.block.id": 42,
    "inkcre.retrieval.profile": 7,
    "http.response.status_code": 429,
  }
  assert PRIVATE not in caplog.text + event.model_dump_json()
