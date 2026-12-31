"""Storage configuration shared by the database catalog and the runtime drivers."""

from pathlib import PurePosixPath
from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlmodel import SQLModel
from yarl import URL

DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
StorageSecret = Annotated[SecretStr, Field(min_length=1)]


class HTTPStorageConfig(SQLModel):
  """Configuration for bounded HTTP byte retrieval."""

  timeout: int = Field(default=30, gt=0)
  follow_redirects: bool = True
  max_response_bytes: int = Field(default=DEFAULT_MAX_RESPONSE_BYTES, gt=0)


class PostgreSQLBinaryStorageConfig(SQLModel):
  pass


class RemoteStorageConfig(SQLModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  endpoint: str = Field(
    min_length=1, description="HTTP(S) collection URL including any object prefix."
  )
  timeout: int = Field(default=30, gt=0, strict=True)
  max_bytes: int = Field(default=DEFAULT_MAX_RESPONSE_BYTES, gt=0, strict=True)

  @field_validator("endpoint")
  @classmethod
  def validate_endpoint(cls, value: str) -> str:
    if value != value.strip() or any(char in value for char in "?#\\\r\n\t"):
      raise ValueError(
        "Storage endpoint must be an HTTP(S) URL without a query or fragment"
      )
    url = URL(value)
    if url.scheme not in ("http", "https") or not url.host or "@" in urlsplit(value).netloc:
      raise ValueError("Storage endpoint must be an absolute HTTP(S) URL without userinfo")
    return str(url).rstrip("/")


class WebDAVStorageConfig(RemoteStorageConfig):
  username: str = Field(min_length=1, pattern=r"^[^:]+$")
  password: StorageSecret


class S3StorageConfig(RemoteStorageConfig):
  region: str = Field(min_length=1)
  access_key_id: str = Field(min_length=1)
  secret_access_key: StorageSecret
  session_token: StorageSecret | None = None

  @field_validator("endpoint")
  @classmethod
  def encode_s3_endpoint_path(cls, value: str) -> str:
    url = URL(value, encoded=True)
    return str(url.with_path(url.raw_path.replace("+", "%2B"), encoded=True)).rstrip("/")


BUCKET_PATTERN = r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$"
REGION_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)+$"
PREFIX_PATTERN = r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$"
PREFIX_MAX_LENGTH = 986


class AliyunOSSStorageConfig(SQLModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  bucket: str = Field(pattern=BUCKET_PATTERN)
  region: str = Field(pattern=REGION_PATTERN)
  prefix: str = Field(pattern=PREFIX_PATTERN, max_length=PREFIX_MAX_LENGTH)
  access_key_id: str = Field(min_length=1)
  secret_access_key: StorageSecret
  session_token: StorageSecret | None = None
  timeout: int = Field(default=30, gt=0, strict=True)
  max_bytes: int = Field(default=DEFAULT_MAX_RESPONSE_BYTES, gt=0, strict=True)


class IPFSStorageConfig(RemoteStorageConfig):
  endpoint: str = Field(
    min_length=1, description="Private Kubo HTTP RPC base URL before /api/v0."
  )
  bearer_token: StorageSecret | None = None


class SFTPStorageConfig(SQLModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  host: str = Field(min_length=1)
  port: int = Field(default=22, ge=1, le=65535, strict=True)
  username: str = Field(min_length=1)
  known_hosts: str = Field(min_length=1)
  directory: str = Field(min_length=1)
  password: StorageSecret | None = None
  private_key: StorageSecret | None = None
  private_key_passphrase: StorageSecret | None = None
  timeout: int = Field(default=30, gt=0, strict=True)
  max_bytes: int = Field(default=DEFAULT_MAX_RESPONSE_BYTES, gt=0, strict=True)

  @field_validator("directory")
  @classmethod
  def validate_directory(cls, value: str) -> str:
    directory = PurePosixPath(value)
    if not directory.is_absolute() or ".." in directory.parts or "\x00" in value:
      raise ValueError("SFTP storage directory must be an absolute path without traversal")
    return str(directory)

  @model_validator(mode="after")
  def validate_authentication(self) -> Self:
    if (self.password is None) == (self.private_key is None):
      raise ValueError("Configure either an SFTP password or a private key")
    if self.private_key_passphrase is not None and self.private_key is None:
      raise ValueError("An SFTP passphrase requires a private key")
    if not self.known_hosts.strip():
      raise ValueError("Configure a trusted SSH host key in known_hosts")
    return self
