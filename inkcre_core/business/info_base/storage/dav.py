from base64 import b64encode
from datetime import datetime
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


class WebDAVError(ValueError):
  """The configured DAV collection cannot complete the requested operation."""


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


def authorization(username: str, password: SecretStr) -> str:
  credentials = f"{username}:{password.get_secret_value()}"
  return "Basic " + b64encode(credentials.encode()).decode("ascii")


class WebDAVConnection(BaseModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  root_url: str
  username: str = Field(min_length=1, pattern=r"^[^:\r\n]+$")
  password: SecretStr = Field(min_length=1)

  def authorization(self) -> str:
    return authorization(self.username, self.password)

  @field_validator("root_url")
  @classmethod
  def _validate_root(cls, value: str) -> str:
    return str(canonical_url(value, collection=True))


def load_connection(connection_id: str, collection_url: str) -> WebDAVConnection:
  raw = os.getenv(f"INKCRE_WEBDAV_CONNECTION_{connection_id}")
  if not raw:
    raise WebDAVError("WebDAV connection is missing on this Peer")
  try:
    connection = WebDAVConnection.model_validate_json(raw)
  except (ValidationError, ValueError):
    raise WebDAVError("WebDAV connection configuration is invalid") from None
  relative_parts(URL(connection.root_url, encoded=True), URL(collection_url, encoded=True))
  return connection


def strong_etag(value: str | None) -> str | None:
  if value and re.fullmatch(r'"[^"\x00-\x20\x7f]*"', value):
    return value
  return None


def resource_url(root: URL, path: str) -> URL:
  """Encode a decoded relative path exactly once. Never let URL joining change roots."""
  if not path:
    return root
  suffix = quote(path, safe="/")
  parts = _path_parts("/" + suffix)
  if not parts:
    raise WebDAVError("Invalid empty WebDAV path")
  return root.with_path(root.raw_path + suffix, encoded=True)


class WebDAVPointer(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
  path: str = Field(min_length=1)
  etag: str | None = None
  modified_at: datetime | None = None
  expected_size: int | None = Field(default=None, ge=0)

  @field_validator("path")
  @classmethod
  def file_only(cls, value: str) -> str:
    if value.endswith("/"):
      raise ValueError("Expected a WebDAV file path")
    return value

  @field_validator("etag")
  @classmethod
  def valid_etag(cls, value: str | None) -> str | None:
    if value is not None and not strong_etag(value):
      raise ValueError("Expected a strong ETag")
    return value
