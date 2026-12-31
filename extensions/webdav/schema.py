import os
import re
from urllib.parse import quote, unquote, urlsplit

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  SecretStr,
  ValidationError,
  field_validator,
)
from yarl import URL

from inkcre_core.business.info_base.files import MAX_FILE_BYTES

REVISION_RESOLVER = "extensions.webdav.revision.v1"
CONTAINS_RELATION = "contains"
CONTENT_RELATION = "content"


class WebDAVError(ValueError):
  """An unusable or rejected read of an existing collection."""


def _path_parts(path: str) -> tuple[str, ...]:
  if not path.startswith("/") or re.search(r"%(?![0-9a-fA-F]{2})", path):
    raise WebDAVError("Invalid WebDAV path")
  parts = tuple(
    unquote(part, errors="strict") for part in path[1:].removesuffix("/").split("/")
  )
  if parts == ("",):
    return ()
  for part in parts:
    if (
      not part
      or part in {".", ".."}
      or "/" in part
      or "\\" in part
      or any(ord(char) < 32 or ord(char) == 127 for char in part)
      or re.search(r"%(?:2e|2f|5c|25)", part, re.IGNORECASE)
    ):
      raise WebDAVError("Invalid WebDAV path component")
  return parts


def canonical_url(value: str, *, collection: bool) -> URL:
  if (
    value != value.strip()
    or any(char in value for char in "?#\\")
    or any(ord(char) < 32 for char in value)
  ):
    raise WebDAVError("Invalid WebDAV URL")
  parsed = urlsplit(value)
  if (
    parsed.scheme not in {"http", "https"}
    or not parsed.hostname
    or "@" in parsed.netloc
    or (collection and not parsed.path.endswith("/"))
    or (not collection and parsed.path.endswith("/"))
  ):
    raise WebDAVError("Use an absolute WebDAV URL with an explicit collection path")
  if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
    raise WebDAVError("WebDAV credentials require HTTPS")
  parts = _path_parts(parsed.path)
  path = "/" + "/".join(quote(part, safe="") for part in parts)
  if collection and parts:
    path += "/"
  origin = URL.build(scheme=parsed.scheme, host=parsed.hostname, port=parsed.port)
  return origin.with_path(path, encoded=True)


def relative_parts(root: URL, target: URL) -> tuple[str, ...]:
  try:
    root_parts = _path_parts(root.raw_path)
    parts = _path_parts(target.raw_path)
    if root.origin() != target.origin() or parts[: len(root_parts)] != root_parts:
      raise WebDAVError("WebDAV path is outside the configured collection")
  except ValueError:
    raise WebDAVError("WebDAV path is outside the configured collection") from None
  return parts[len(root_parts) :]


class WebDAVSourceConfig(BaseModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  collection_url: str = Field(description="Directory URL ending in /")
  connection_id: str = Field(
    pattern=r"^[A-Z][A-Z0-9_]{0,63}$",
    description="Deployment connection ID in INKCRE_WEBDAV_CONNECTION_<ID>",
  )
  request_timeout_seconds: int = Field(default=30, gt=0)
  max_listing_bytes: int = Field(default=8 * 1024 * 1024, gt=0)
  max_file_bytes: int = Field(default=MAX_FILE_BYTES, gt=0)

  @field_validator("collection_url")
  @classmethod
  def _validate_collection(cls, value: str) -> str:
    return str(canonical_url(value, collection=True))


class WebDAVConnection(BaseModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  root_url: str
  username: str = Field(min_length=1, pattern=r"^[^:\r\n]+$")
  password: SecretStr = Field(min_length=1)

  @field_validator("root_url")
  @classmethod
  def _validate_root(cls, value: str) -> str:
    return str(canonical_url(value, collection=True))


def load_connection(config: WebDAVSourceConfig) -> WebDAVConnection:
  raw = os.getenv(f"INKCRE_WEBDAV_CONNECTION_{config.connection_id}")
  if not raw:
    raise WebDAVError("WebDAV connection is missing on this Peer")
  try:
    connection = WebDAVConnection.model_validate_json(raw)
  except (ValidationError, ValueError):
    raise WebDAVError("WebDAV connection configuration is invalid") from None
  relative_parts(
    URL(connection.root_url, encoded=True), URL(config.collection_url, encoded=True)
  )
  return connection


class FileRevision(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True)

  url: str
  path: str
  sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
  etag: str | None = None
  last_modified: str | None = None
