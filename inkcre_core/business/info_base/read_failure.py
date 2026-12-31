"""Classify source failures without copying exception messages, paths or signed URLs."""

import socket
import ssl
from typing import Literal

import aiohttp
import asyncssh

from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.schemas.info_base.read_failure import ReadFailure, is_read_failure
from .resolver.contracts import ResolverContentError
from .storage.http import StorageContentTooLargeError
from .storage.postgresql import StorageBlobNotFoundError
from .storage.remote import RemoteObjectNotFound, StorageRequestError


logger = DiagnosticLogger(__name__)


def read_failure_reason(error: Exception) -> str:
  if isinstance(
    error, (aiohttp.ClientResponseError, StorageRequestError, RemoteObjectNotFound)
  ):
    if isinstance(error, aiohttp.TooManyRedirects):
      return ReadFailure.REDIRECT
    if isinstance(error, aiohttp.ContentTypeError):
      return ReadFailure.INVALID_CONTENT
    code = f"http_{error.status}"
    if is_read_failure(code):
      return code
  if isinstance(error, TimeoutError):
    return ReadFailure.TIMEOUT
  if isinstance(error, (aiohttp.ClientConnectorDNSError, socket.gaierror)):
    return ReadFailure.DNS
  if isinstance(
    error, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch, ssl.SSLError)
  ):
    return ReadFailure.TLS
  if isinstance(error, aiohttp.ClientPayloadError):
    return ReadFailure.PAYLOAD
  if isinstance(error, aiohttp.InvalidURL):
    return ReadFailure.INVALID_URL
  if isinstance(
    error, (aiohttp.ClientConnectionError, ConnectionError, asyncssh.ConnectionLost)
  ):
    return ReadFailure.CONNECTION
  if isinstance(error, StorageContentTooLargeError):
    return ReadFailure.TOO_LARGE
  if isinstance(error, ResolverContentError):
    return ReadFailure.INVALID_CONTENT
  if isinstance(error, (StorageBlobNotFoundError, FileNotFoundError)):
    return ReadFailure.NOT_FOUND
  if isinstance(
    error, (PermissionError, asyncssh.PermissionDenied, asyncssh.SFTPPermissionDenied)
  ):
    return ReadFailure.PERMISSION
  return ReadFailure.UNKNOWN


def report_read_failure(
  operation: str,
  error: Exception,
  *,
  entity: tuple[Literal["block", "relation"], int],
  profile: int | None = None,
) -> str | None:
  reason = read_failure_reason(error)
  details = {
    "operation": operation,
    "reason": reason,
    "error.type": type(error).__name__,
    f"inkcre.{entity[0]}.id": entity[1],
    "inkcre.retrieval.profile": profile,
  }
  if reason.startswith("http_"):
    details["http.response.status_code"] = int(reason[5:])
  logger.warning(
    "%s failed: %s",
    operation,
    reason,
    extra={key: value for key, value in details.items() if value is not None},
  )
  return None if reason == ReadFailure.UNKNOWN else reason
