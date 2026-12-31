"""Safe, bounded reason codes shared by indexing reports and status readers."""

from enum import StrEnum
import re


DEFERRED_HTTP_REASONS = ("http_403", "http_404", "http_410")


class ReadFailure(StrEnum):
  TIMEOUT = "source_timeout"
  DNS = "source_dns"
  TLS = "source_tls"
  CONNECTION = "source_connection"
  PAYLOAD = "source_payload"
  REDIRECT = "source_redirect"
  INVALID_URL = "source_invalid_url"
  TOO_LARGE = "source_too_large"
  INVALID_CONTENT = "source_invalid_content"
  NOT_FOUND = "source_not_found"
  PERMISSION = "source_permission"
  UNKNOWN = "source_failed"


def is_read_failure(reason: object) -> bool:
  return isinstance(reason, str) and (
    reason in ReadFailure or re.fullmatch(r"http_[1-5][0-9]{2}", reason) is not None
  )
