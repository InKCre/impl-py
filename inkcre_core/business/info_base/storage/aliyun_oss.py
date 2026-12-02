"""Immutable byte storage in a private Alibaba Cloud OSS prefix."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import uuid4

import aiohttp
import pydantic
import sqlmodel
from alibabacloud_oss_v2.signer.v4 import SignerV4
from alibabacloud_oss_v2.types import Credentials, HttpRequest, SigningContext
from yarl import URL

from inkcre_core.persistence.info_base.storage import StorageRepository
from inkcre_core.utils.base import AIOHTTP_CONNECTOR_GETTER

from .external import ExternalWritableStorage, serialize_uuid_pointer
from .http import (
  DEFAULT_MAX_RESPONSE_BYTES,
  StorageContentTooLargeError,
  read_response_bytes,
)
from .remote import StorageRequestError


BUCKET_PATTERN = r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$"
REGION_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)+$"
PREFIX_PATTERN = r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$"
PREFIX_MAX_LENGTH = 986  # OSS allows 1023 bytes for the prefix, slash and UUID together.


class AliyunOSSStorageConfig(sqlmodel.SQLModel):
  model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)

  bucket: str = pydantic.Field(pattern=BUCKET_PATTERN)
  region: str = pydantic.Field(pattern=REGION_PATTERN)
  prefix: str = pydantic.Field(pattern=PREFIX_PATTERN, max_length=PREFIX_MAX_LENGTH)
  access_key_id: str = pydantic.Field(min_length=1)
  secret_access_key: pydantic.SecretStr = pydantic.Field(min_length=1)
  session_token: pydantic.SecretStr | None = pydantic.Field(default=None, min_length=1)
  timeout: int = pydantic.Field(default=30, gt=0, strict=True)
  max_bytes: int = pydantic.Field(default=DEFAULT_MAX_RESPONSE_BYTES, gt=0, strict=True)


class AliyunOSSStorage(
  ExternalWritableStorage[AliyunOSSStorageConfig],
  stg_type="aliyun_oss",
  config_cls=AliyunOSSStorageConfig,
):
  """Create and delete deployment-owned immutable OSS objects."""

  def __post_init__(self) -> None:
    config = self._config
    self._endpoint = URL.build(
      scheme="https", host=f"{config.bucket}.oss-{config.region}.aliyuncs.com"
    )
    self._credentials = Credentials(
      config.access_key_id,
      config.secret_access_key.get_secret_value(),
      config.session_token.get_secret_value() if config.session_token is not None else None,
    )

  def serialize_pointer(self, pointer: str) -> str:
    return serialize_uuid_pointer(pointer)

  async def get_raw_content(self, block_content: str) -> bytes:
    async with self._request("GET", block_content) as response:
      if response.status == 404:
        raise LookupError(f"OSS storage object {block_content} not found")
      if response.status != 200:
        raise StorageRequestError("OSS GET", response.status)
      return await read_response_bytes(response, self._config.max_bytes)

  async def write_content(self, content: bytes, storage: StorageRepository | None) -> str:
    if len(content) > self._config.max_bytes:
      raise StorageContentTooLargeError(
        f"Storage content exceeded {self._config.max_bytes} bytes"
      )
    pointer = str(uuid4())
    async with self._request("PUT", pointer, content=content) as response:
      if response.status != 200:
        raise StorageRequestError("OSS PUT", response.status)
    return pointer

  async def update_content(
    self, block_content: str, content: bytes, storage: StorageRepository | None
  ) -> bool:
    raise NotImplementedError(
      "OSS objects are immutable; create a new storage object instead"
    )

  async def delete_content(
    self, block_content: str, storage: StorageRepository | None
  ) -> bool:
    async with self._request("DELETE", block_content) as response:
      if response.status != 204:
        raise StorageRequestError("OSS DELETE", response.status)
    return True

  @asynccontextmanager
  async def _request(
    self, method: str, pointer: str, *, content: bytes | None = None
  ) -> AsyncGenerator[aiohttp.ClientResponse, None]:
    config = self._config
    key = f"{config.prefix}/{self.serialize_pointer(pointer)}"
    url = self._endpoint.with_path(f"/{key}")
    headers = {}
    if content is not None:
      headers = {
        "Content-Type": "application/octet-stream",
        "x-oss-forbid-overwrite": "true",
      }
    request = HttpRequest(method=method, url=str(url), headers=headers)
    SignerV4().sign(
      SigningContext(
        product="oss",
        region=config.region,
        bucket=config.bucket,
        key=key,
        request=request,
        credentials=self._credentials,
      )
    )
    async with aiohttp.ClientSession(
      connector=AIOHTTP_CONNECTOR_GETTER(),
      timeout=aiohttp.ClientTimeout(total=config.timeout),
    ) as session:
      async with session.request(
        method, url, data=content, headers=request.headers.items(), allow_redirects=False
      ) as response:
        yield response
