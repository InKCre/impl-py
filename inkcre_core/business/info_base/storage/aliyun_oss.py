from contextlib import AbstractAsyncContextManager
from uuid import uuid4

import aiohttp
from alibabacloud_oss_v2.signer.v4 import SignerV4
from alibabacloud_oss_v2.types import Credentials, HttpRequest, SigningContext
from yarl import URL

from inkcre_core.database_contract.storage import (
  AliyunOSSStorageConfig as AliyunOSSStorageConfig,
  BUCKET_PATTERN as BUCKET_PATTERN,
  REGION_PATTERN as REGION_PATTERN,
  PREFIX_PATTERN as PREFIX_PATTERN,
  PREFIX_MAX_LENGTH as PREFIX_MAX_LENGTH,
)
from inkcre_core.persistence.info_base.storage import StorageRepository
from inkcre_core.utils.base import http_ssl_context

from .external import ExternalWritableStorage, serialize_uuid_pointer
from .http import check_storage_size, read_response_bytes
from .remote import RemoteObjectNotFound, StorageRequestError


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
        raise RemoteObjectNotFound("OSS storage object not found")
      if response.status != 200:
        raise StorageRequestError("OSS GET", response.status)
      return await read_response_bytes(response, self._config.max_bytes)

  async def write_content(self, content: bytes, storage: StorageRepository | None) -> str:
    check_storage_size(len(content), self._config.max_bytes)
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

  def _request(
    self, method: str, pointer: str, *, content: bytes | None = None
  ) -> AbstractAsyncContextManager[aiohttp.ClientResponse]:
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
    return aiohttp.request(
      method,
      url,
      data=content,
      headers=request.headers.items(),
      allow_redirects=False,
      timeout=aiohttp.ClientTimeout(total=self._config.timeout),
      ssl=http_ssl_context(),
    )
