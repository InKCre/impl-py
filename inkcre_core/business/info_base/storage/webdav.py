from email.utils import format_datetime
from typing import Self

import aiohttp
import pydantic
from yarl import URL

from .remote import (
  RemoteHTTPStorage,
  RemoteStorageConfig,
  StorageRequestError,
  RemoteObjectNotFound,
)
from .dav import (
  authorization,
  WebDAVPointer,
  canonical_url,
  load_connection,
  strong_etag,
  resource_url,
)
from .http import StorageContentTooLargeError, read_response_bytes


class WebDAVStorageConfig(RemoteStorageConfig):
  username: str | None = pydantic.Field(default=None, min_length=1, pattern=r"^[^:]+$")
  password: pydantic.SecretStr | None = pydantic.Field(default=None, min_length=1)
  connection_id: str | None = pydantic.Field(
    default=None, pattern=r"^[A-Z][A-Z0-9_]{0,63}$"
  )

  @pydantic.model_validator(mode="after")
  def authentication(self) -> Self:
    if self.connection_id is None:
      if not self.username or not self.password:
        raise ValueError("WebDAV needs credentials or a deployment connection")
    elif self.username is not None or self.password is not None:
      raise ValueError("WebDAV deployment connections supply their own credentials")
    return self

  def authorization(self) -> str:
    if self.connection_id:
      connection = load_connection(self.connection_id, self.endpoint + "/")
      return connection.authorization()
    assert self.username and self.password
    return authorization(self.username, self.password)


class WebDAVStorage(
  RemoteHTTPStorage[WebDAVStorageConfig], stg_type="webdav", config_cls=WebDAVStorageConfig
):
  """WebDAV UUID objects and conditionally readable, externally owned references."""

  async def get_raw_content(self, block_content: str) -> bytes:
    if not self._config.connection_id or not block_content.startswith("{"):
      return await super().get_raw_content(block_content)
    # Only the read path accepts references. Generic update, deletion and
    # write rollback still accept deployment-owned UUIDs exclusively.
    pointer = WebDAVPointer.model_validate_json(block_content)
    root = canonical_url(self._config.endpoint + "/", collection=True)
    url = resource_url(root, pointer.path)
    if pointer.expected_size is not None and pointer.expected_size > self._config.max_bytes:
      raise StorageContentTooLargeError(
        f"WebDAV reference declares {pointer.expected_size} bytes"
        f", limit is {self._config.max_bytes}"
      )
    headers = {"If-Match": pointer.etag} if pointer.etag else {}
    if not headers and pointer.modified_at is not None:
      headers["If-Unmodified-Since"] = format_datetime(pointer.modified_at, usegmt=True)
    async with self._request_url("GET", url, headers=headers) as response:
      if response.status == 404:
        raise RemoteObjectNotFound("WebDAV file not found")
      if response.status != 200:
        raise StorageRequestError("GET", response.status)
      if pointer.etag and response.headers.get("ETag", pointer.etag) != pointer.etag:
        raise StorageRequestError("GET", 412)
      # Some servers reuse ETags for two updates in one clock tick.
      content = await read_response_bytes(response, self._config.max_bytes)
      if pointer.expected_size is not None and len(content) != pointer.expected_size:
        raise StorageRequestError("GET", 412)
      return content

  def _update_condition(self, response: aiohttp.ClientResponse) -> str:
    etag = strong_etag(response.headers.get("ETag"))
    if not etag:
      raise OSError("WebDAV storage HEAD response must include a strong ETag for update")
    return etag

  def _authorize(
    self, method: str, url: URL, headers: dict[str, str], content: bytes | None
  ) -> None:
    headers["Authorization"] = self._config.authorization()
