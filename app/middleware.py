import time
from typing import Callable
import uuid

from fastapi import HTTPException, Request, Response
import jwt
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from inkcre_core.auth import decode_peer_jwt, create_peer_jwt as sign_peer_jwt
from app.settings import settings
from inkcre_core.libs.obsrv.log_record import TRACE_ID
from inkcre_core.libs.obsrv.telemetry import HTTP_REQUEST_ID
from inkcre_core.libs.obsrv.main import get_logger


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


class LoggingMiddleware(BaseHTTPMiddleware):
  """Middleware for logging requests, responses, and exceptions with trace ID."""

  def __init__(self, app: ASGIApp):
    super().__init__(app)
    self.logger = get_logger()

  async def dispatch(self, request: Request, call_next: Callable) -> Response:
    """Process request and log with trace ID.

    Args:
        request: The incoming request
        call_next: Next middleware/handler in chain

    Returns:
        Response from the handler
    """
    trace_id = HTTP_REQUEST_ID.get() or f"fastapi.request.${uuid.uuid4()}"

    request.state.trace_id = trace_id
    token = TRACE_ID.set(trace_id)

    start_time = time.time()
    self.logger.debug(
      f"Request started: {request.method} {request.url.path}",
      extra={
        "method": request.method,
        "path": request.url.path,
      },
    )

    try:
      response = await call_next(request)

      duration = time.time() - start_time

      self.logger.debug(
        f"Request completed: {request.method} {request.url.path}",
        extra={
          "status_code": response.status_code,
          "duration_ms": int(duration * 1000),
        },
      )

      response.headers["X-trace-ID"] = trace_id

      return response

    except Exception as e:
      duration = time.time() - start_time

      self.logger.error(
        f"Request failed: {request.method} {request.url.path} - {str(e)}",
        extra={
          "error.type": type(e).__name__,
          "error.message": str(e),
          "duration_ms": int(duration * 1000),
        },
      )

      raise
    finally:
      TRACE_ID.reset(token)


class JWTMiddleware(BaseHTTPMiddleware):
  """Middleware for JWT authentication."""

  def __init__(self, app: ASGIApp):
    super().__init__(app)
    self.jwt_secret = settings.jwt_secret

  async def dispatch(self, request: Request, call_next: Callable) -> Response:
    """Validate JWT token from Authorization header.

    Args:
        request: The incoming request
        call_next: Next middleware/handler in chain

    Returns:
        Response from the handler
    """
    if (
      request.url.path in {"/heartbeat", "/livez", "/readyz"}
      or request.url.path == "/docs"
      or request.url.path.startswith("/openapi.json")
    ):
      return await call_next(request)

    require_peer_jwt(request)

    return await call_next(request)
