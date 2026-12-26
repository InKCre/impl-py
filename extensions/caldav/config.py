from urllib.parse import urlsplit, urlunsplit

import httpx
from joserfc.jwk import ECKey
from pydantic import BaseModel, ConfigDict, Field, field_validator

from inkcre_core.schemas.info_base.storage import StorageID


def nextcloud_collection_url(value: str) -> str:
  if not value.isascii() or any(ord(char) <= 32 or char == "\\" for char in value):
    raise ValueError("Nextcloud collection URL must be ASCII with URL-encoded paths")
  url = urlsplit(value)
  if (
    url.scheme != "https"
    or not url.netloc
    or not url.hostname
    or url.username is not None
    or url.password is not None
    or url.query
    or url.fragment
    or not url.path.endswith("/")
    or url.path == "/"
    or value != urlunsplit(url)
  ):
    raise ValueError("Nextcloud collection requires an HTTPS collection URL ending in /")
  try:
    canonical = httpx.URL(value)
  except httpx.InvalidURL:
    raise ValueError("Invalid Nextcloud collection URL") from None
  if not canonical.host or canonical.raw_path.decode() != url.path:
    raise ValueError("Nextcloud collection requires a canonical path")
  return str(canonical)


class NextcloudWritebackConfig(BaseModel):
  model_config = ConfigDict(extra="forbid")
  collections: dict[str, str]

  @field_validator("collections")
  @classmethod
  def validate_collections(cls, value: dict[str, str]) -> dict[str, str]:
    normalized = {path: nextcloud_collection_url(url) for path, url in value.items()}
    if len(set(normalized.values())) != len(normalized):
      raise ValueError("A Nextcloud collection must have one local collection")
    return normalized


class CalDAVConfig(BaseModel):
  model_config = ConfigDict(extra="forbid")

  password: str | None = Field(
    default=None,
    min_length=32,
    max_length=128,
    json_schema_extra={"format": "password"},
    description="DAV 专用密码（至少 32 字符）。用户名固定为 inkcre；清空密码撤销访问。",
  )

  nextcloud_writeback: NextcloudWritebackConfig | None = None

  attachment_storage_id: StorageID | None = Field(
    default=None,
    strict=True,
    ge=-(2**31),
    lt=2**31,
    description="新增内嵌媒体的可写存储或存储池 ID。留空使用 PostgreSQL。",
  )

  conflict_public_key: str | None = Field(
    default=None,
    max_length=256,
    description="单任务冲突对照用 P-256 公钥 PEM。默认保护模式下留空仅输出脱敏差异。",
  )

  @field_validator("conflict_public_key")
  @classmethod
  def validate_public_key(cls, value: str | None) -> str | None:
    if value is None:
      return None
    try:
      key = ECKey.import_key(value)
      if key.curve_name == "P-256" and key.as_pem().decode().strip() == value.strip():
        return value
    except Exception:
      pass
    raise ValueError("Expected a P-256 public key in PEM format")
