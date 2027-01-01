"""Bounded error metadata. No exception messages, URLs, body text or arbitrary headers."""

import re
import socket
import ssl
from dataclasses import dataclass
from typing import Literal

import httpx


FailureCategory = Literal[
  "http", "cloudfront_blocked", "timeout", "dns", "tls", "connection"
]


@dataclass(frozen=True)
class Failure:
  error_type: str
  status: int | None = None
  category: FailureCategory | None = None
  request_id: str | None = None

  def attributes(self) -> dict[str, str | int]:
    details: dict[str, str | int] = {"error.type": self.error_type}
    if self.status is not None:
      details["inkcre.upstream.status"] = self.status
    if self.category:
      details["inkcre.failure.category"] = self.category
    if self.request_id:
      details["inkcre.upstream.request_id"] = self.request_id
    return details


class UpstreamResponse(Exception):
  """Safe explicit cause when an adapter translates an HTTP response."""

  def __init__(self, response: httpx.Response):
    super().__init__(response.status_code)
    self.status = response.status_code
    try:
      prefix = response.content[:4096]
    except httpx.ResponseNotRead:
      prefix = b""
    self.blocked = (
      self.status == 403
      and response.headers.get("server", "").lower() == "cloudfront"
      and b"request blocked" in prefix.lower()
    )
    # Only accept known correlation formats, never a free-form header or body ID.
    cf_id = response.headers.get("x-amz-cf-id", "")
    request_id = response.headers.get("x-request-id", "")
    self.request_id = None
    if re.fullmatch(r"[A-Za-z0-9_-]{54}==", cf_id):
      self.request_id = cf_id
    elif re.fullmatch(
      r"(?:req_)?(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})",
      request_id,
    ):
      self.request_id = request_id


def describe_failure(error: BaseException) -> Failure:
  """Honor explicit causes only. A broken SDK exception must never replace the failure."""
  name = type(error).__name__[:128]
  try:
    cause: BaseException | None = error
    for _ in range(8):
      if cause is None:
        break
      response = getattr(cause, "response", None)
      if isinstance(response, httpx.Response):
        cause = UpstreamResponse(response)
      if isinstance(cause, UpstreamResponse):
        return Failure(
          name,
          cause.status,
          "cloudfront_blocked" if cause.blocked else "http",
          cause.request_id,
        )
      status = getattr(cause, "status", None)
      if type(status) is int and 400 <= status < 600:
        return Failure(name, status, "http")
      if isinstance(cause, (TimeoutError, httpx.TimeoutException)):
        return Failure(name, category="timeout")
      if isinstance(cause, socket.gaierror):
        return Failure(name, category="dns")
      if isinstance(cause, ssl.SSLError):
        return Failure(name, category="tls")
      if isinstance(cause, (ConnectionError, httpx.NetworkError)):
        return Failure(name, category="connection")
      cause = cause.__cause__
  except Exception:
    pass
  return Failure(name)
