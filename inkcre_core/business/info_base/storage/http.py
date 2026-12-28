from __future__ import annotations

from io import BytesIO

import aiohttp

from inkcre_core.database_contract.storage import (
  HTTPStorageConfig as HTTPStorageConfig,
  DEFAULT_MAX_RESPONSE_BYTES as DEFAULT_MAX_RESPONSE_BYTES,
)
from inkcre_core.utils.base import AIOHTTP_CONNECTOR_GETTER

from .main import Storage


__all__ = [
  "HTTPStorageConfig",
  "HTTPStorage",
  "StorageContentTooLargeError",
]


READ_CHUNK_BYTES = 64 * 1024


class StorageContentTooLargeError(ValueError):
  """The configured byte boundary was exceeded while hydrating content."""


def check_storage_size(size: int, maximum: int) -> None:
  """Apply the same object byte limit to writes and remote reads."""
  if size > maximum:
    raise StorageContentTooLargeError(f"Storage content exceeded {maximum} bytes")


class HTTPStorage(
  Storage[HTTPStorageConfig, bytes],
  stg_type="http",
  config_cls=HTTPStorageConfig,
):
  """Fetch opaque bytes over HTTP(S) without assigning content semantics."""

  @staticmethod
  def _url(block_content: str) -> str:
    url = block_content.strip()
    if not url.lower().startswith(("http://", "https://")):
      raise ValueError("HTTP storage pointer must use http:// or https://")
    return url

  def get_transfer_url(self, block_content: str) -> str:
    return self._url(block_content)

  async def get_raw_content(self, block_content: str) -> bytes:
    url = self._url(block_content)

    async with (
      aiohttp.ClientSession(
        connector=AIOHTTP_CONNECTOR_GETTER(),
        timeout=aiohttp.ClientTimeout(total=self._config.timeout),
      ) as session,
      session.get(url, allow_redirects=self._config.follow_redirects) as response,
    ):
      response.raise_for_status()
      return await read_response_bytes(response, self._config.max_response_bytes)


async def read_response_bytes(response: aiohttp.ClientResponse, max_bytes: int) -> bytes:
  content_length = response.content_length
  if content_length is not None and content_length > max_bytes:
    raise StorageContentTooLargeError(
      f"HTTP response declares {content_length} bytes; limit is {max_bytes}"
    )

  with BytesIO() as body:
    async for chunk in response.content.iter_chunked(READ_CHUNK_BYTES):
      if body.tell() + len(chunk) > max_bytes:
        raise StorageContentTooLargeError(f"HTTP response exceeded {max_bytes} bytes")
      body.write(chunk)
    return body.getvalue()
