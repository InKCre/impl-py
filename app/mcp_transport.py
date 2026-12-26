"""Observe MCP HTTP negotiation without changing the SDK's transport decisions."""

import json

from mcp_types import jsonrpc
from mcp_types.version import KNOWN_PROTOCOL_VERSIONS
from starlette.types import Message, Receive, Scope

from inkcre_core.libs.obsrv.telemetry import Operation


# Caller hints are diagnostic only. Never use a forwarded header for authorization.
_CLIENTS = {"tunnel", "tunnel_discovery", "deployment_check"}
_METHODS = {
  "initialize",
  "notifications/initialized",
  "notifications/cancelled",
  "ping",
  "tools/list",
  "tools/call",
  "resources/list",
  "resources/templates/list",
  "resources/read",
  "prompts/list",
  "prompts/get",
  "subscriptions/listen",
}
_RPC_ERRORS = {
  jsonrpc.PARSE_ERROR: "parse_error",
  jsonrpc.INVALID_REQUEST: "invalid_request",
  jsonrpc.INVALID_PARAMS: "invalid_params",
  jsonrpc.HEADER_MISMATCH: "header_mismatch",
  jsonrpc.MISSING_REQUIRED_CLIENT_CAPABILITY: "missing_capability",
  jsonrpc.UNSUPPORTED_PROTOCOL_VERSION: "unsupported_protocol_version",
  jsonrpc.METHOD_NOT_FOUND: "method_not_found",
  jsonrpc.INTERNAL_ERROR: "internal_error",
}
_HTTP_ERRORS = {
  400: "bad_request",
  401: "unauthorized",
  403: "forbidden",
  404: "not_found",
  405: "method_not_allowed",
  406: "not_acceptable",
  409: "conflict",
  413: "body_too_large",
  415: "unsupported_media_type",
  421: "invalid_host",
  429: "rate_limited",
  503: "unavailable",
}


class _Envelope:
  """Only inspect bounded JSON envelopes, forwarding every ASGI frame immediately."""

  def __init__(self) -> None:
    self.buffer: bytearray | None = bytearray()

  def read(self, message: Message) -> dict | None:
    if self.buffer is None:
      return None
    body = message.get("body", b"")
    if len(self.buffer) + len(body) > 8192:
      self.buffer = None
      return None
    self.buffer.extend(body)
    if message.get("more_body"):
      return None
    data, self.buffer = self.buffer, None
    try:
      value = json.loads(data)
    except (ValueError, RecursionError):
      return None
    return value if isinstance(value, dict) else None


class MCPTransportObservation:
  def __init__(self, scope: Scope, attrs: dict[str, str | int], receive: Receive):
    self.attrs = attrs
    self._receive = receive
    self.request = _Envelope()
    self.response = _Envelope()
    headers = dict(scope.get("headers", ()))
    client = headers.get(b"x-inkcre-mcp-client", b"").decode("latin-1")
    attrs["inkcre.mcp.client"] = client if client in _CLIENTS else "unmarked"
    version = headers.get(b"mcp-protocol-version")
    if version is not None:
      value = version.decode("latin-1")
      attrs["inkcre.mcp.protocol"] = (
        value if value in KNOWN_PROTOCOL_VERSIONS else "unknown"
      )
    self.content_type = (
      headers.get(b"content-type", b"").lower().startswith(b"application/json")
    )
    self.is_json = False

  async def receive(self) -> Message:
    message = await self._receive()
    if message["type"] == "http.request":
      envelope = self.request.read(message)
      if envelope is not None:
        method = envelope.get("method")
        self.attrs["inkcre.mcp.method"] = (
          method if isinstance(method, str) and method in _METHODS else "other"
        )
    return message

  def observe(self, message: Message, operation: Operation) -> None:
    if message["type"] == "http.response.start":
      headers = dict(message.get("headers", ()))
      self.is_json = (
        headers.get(b"content-type", b"").lower().startswith(b"application/json")
      )
      status = message["status"]
      if status < 400:
        return
      stage = "authentication" if status in (401, 403) else "transport"
      reason = _HTTP_ERRORS.get(status, "server_error" if status >= 500 else "http_error")
      method = self.attrs["http.request.method"]
      if status == 400 and method == "POST" and not self.content_type:
        reason = "invalid_content_type"
      elif status == 406:
        reason = (
          "accept_sse"
          if method == "GET"
          or self.attrs.get("inkcre.mcp.method") == "subscriptions/listen"
          else "accept_json"
        )
      self._failure(operation, stage, reason)
    elif message["type"] == "http.response.body" and self.is_json:
      envelope = self.response.read(message)
      if envelope is None or envelope.get("jsonrpc") != "2.0":
        return
      error = envelope.get("error")
      if isinstance(error, dict):
        code = error.get("code")
        reason = _RPC_ERRORS.get(code) if type(code) is int else None
        # A 406 can also carry the SDK's generic JSON-RPC invalid-request code.
        if self.attrs.get("http.response.status_code") in (200, 400, 404):
          self._failure(operation, "protocol", reason or "rpc_error")

  def _failure(self, operation: Operation, stage: str, reason: str) -> None:
    self.attrs["inkcre.mcp.stage"] = stage
    self.attrs["inkcre.mcp.error_code"] = reason
    operation.outcome = "error"
