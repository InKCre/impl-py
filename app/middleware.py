from collections.abc import Generator
from contextlib import contextmanager, nullcontext
import time
import re

from fastapi import HTTPException, Request
import jwt
from opentelemetry.trace import SpanKind
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from inkcre_core.auth import decode_peer_jwt, create_peer_jwt as sign_peer_jwt
from app.mcp_transport import MCPTransportObservation
from app.settings import settings
from inkcre_core.libs.obsrv.database_traffic import (
  database_traffic_scope,
  observe_database_bytes,
)
from inkcre_core.libs.obsrv.runtime import current_observability
from inkcre_core.libs.obsrv.propagation import extract_context
from inkcre_core.libs.obsrv.telemetry import (
  Operation,
  http_request_scope,
  is_enabled,
  operation,
  record_safely,
)
from inkcre_core.libs.obsrv.main import DiagnosticLogger


def create_peer_jwt(
  secret: str, *, now: float | None = None, lifetime_seconds: int | None = None
) -> str:
  return sign_peer_jwt(
    secret,
    now=now,
    lifetime_seconds=settings.jwt_default_lifetime_seconds
    if lifetime_seconds is None
    else lifetime_seconds,
  )


def require_peer_jwt(request: Request) -> dict:
  """Require the canonical peer JWT for an explicitly protected route tree."""
  auth_header = request.headers.get("Authorization")
  if not auth_header:
    raise HTTPException(
      status_code=401,
      detail="Authorization header missing",
      headers={"WWW-Authenticate": "Bearer"},
    )
  if not auth_header.startswith("Bearer "):
    raise HTTPException(
      status_code=401,
      detail="Invalid authorization header format",
      headers={"WWW-Authenticate": "Bearer"},
    )

  try:
    return decode_peer_jwt(auth_header[7:], settings.jwt_secret)
  except jwt.exceptions.InvalidTokenError as error:
    raise HTTPException(
      status_code=401,
      detail="Invalid token",
      headers={"WWW-Authenticate": "Bearer"},
    ) from error


_HTTP_METHODS = {
  "GET",
  "POST",
  "PUT",
  "PATCH",
  "DELETE",
  "HEAD",
  "OPTIONS",
  "CONNECT",
  "TRACE",
}
_DAV_METHODS = {"PROPFIND", "REPORT", "PROPPATCH", "MKCALENDAR", "MKCOL", "MOVE", "COPY"}


@contextmanager
def _http_operation(
  scope: Scope, attributes: dict[str, str | int], receive: Receive
) -> Generator[tuple[Operation, MCPTransportObservation | None]]:
  if not is_enabled() and current_observability() is None:
    yield Operation(), None
    return
  carrier = {
    key.decode("ascii"): value.decode("latin-1")
    for key, value in scope.get("headers", ())
    if key in {b"traceparent", b"tracestate"}
  }
  request_method = scope["method"]
  method = request_method if request_method in _HTTP_METHODS else "_OTHER"
  database_method = request_method if request_method in _DAV_METHODS else method
  group = scope["path"].partition("/")[2].partition("/")[0]
  if group not in {
    "blocks",
    "caldav",
    "config",
    "extensions",
    "extension-management",
    "graph",
    "jobs",
    "lexical-retrieval",
    "mcp",
    "memos",
    "peers",
    "readyz",
    "relations",
    "semantic-retrieval",
    "sinks",
    "sources",
    "telemetry",
    "telegram",
    "twitter",
  }:
    group = "other"
  attributes["http.request.method"] = method
  transport = None
  if re.fullmatch(r"/sinks/[0-9]+/mcp/?", scope["path"]):
    # Only export a route template, never the raw sink ID or a download token.
    attributes["http.route"] = "/sinks/{sink_id}/mcp"
    transport = MCPTransportObservation(scope, attributes, receive)
  with (
    database_traffic_scope("http", f"{group}.{database_method}"),
    operation(
      "http.server",
      attributes=attributes,
      context=extract_context(carrier),
      kind=SpanKind.SERVER,
    ) as observation,
    observe_database_bytes(attributes) if transport is not None else nullcontext(),
  ):
    yield observation, transport


class LoggingMiddleware:
  """Forward ASGI frames immediately and observe the whole request lifetime."""

  def __init__(self, app: ASGIApp) -> None:
    self.app = app
    self.logger = DiagnosticLogger()

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      return await self.app(scope, receive, send)

    attributes: dict[str, str | int] = {}
    method, path = scope["method"], scope["path"]
    started = time.monotonic()
    status: int = 0

    async def traced_send(message: Message) -> None:
      nonlocal status
      if message["type"] == "http.response.start":
        status = message["status"]
        MutableHeaders(scope=message)["X-trace-ID"] = trace_id
        attributes["http.response.status_code"] = status
        if status >= 500:
          observation.outcome = "error"
        route = getattr(scope.get("route"), "path", None)
        if transport is None and isinstance(route, str):
          observation.set_attribute("http.route", route)
      if transport is not None:
        record_safely(transport.observe, message, observation)
      await send(message)

    with (
      http_request_scope() as trace_id,
      _http_operation(scope, attributes, receive) as (observation, transport),
    ):
      scope.setdefault("state", {})["trace_id"] = trace_id
      try:
        self.logger.debug(
          "Request started: %s %s", method, path, extra={"method": method, "path": path}
        )
        await self.app(scope, transport.receive if transport else receive, traced_send)
      except Exception as error:
        message = record_safely(str, error)
        self.logger.error(
          "Request failed: %s %s - %s",
          method,
          path,
          message,
          extra={
            "error.type": type(error).__name__,
            "error.message": message,
            "duration_ms": int((time.monotonic() - started) * 1000),
          },
        )
        raise
      else:
        self.logger.debug(
          "Request completed: %s %s",
          method,
          path,
          extra={
            "status_code": status,
            "duration_ms": int((time.monotonic() - started) * 1000),
          },
        )
