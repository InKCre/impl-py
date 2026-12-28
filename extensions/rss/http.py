from __future__ import annotations

import dataclasses

import aiohttp

from inkcre_core.business.info_base.storage.http import (
  READ_CHUNK_BYTES as READ_CHUNK_BYTES,
  StorageContentTooLargeError,
  read_response_bytes,
)
from inkcre_core.utils.base import AIOHTTP_CONNECTOR_GETTER

from .schema import FeedSourceConfig


class ResponseBodyTooLargeError(ValueError):
  """An HTTP response exceeded the caller-owned byte boundary."""


@dataclasses.dataclass(frozen=True)
class HTTPBytesResponse:
  status: int
  body: bytes
  effective_url: str
  etag: str | None
  last_modified: str | None
  content_type: str | None
  headers: dict[str, str]


@dataclasses.dataclass(frozen=True)
class HTTPFetchOptions:
  timeout_seconds: int
  max_response_bytes: int
  user_agent: str

  @classmethod
  def for_source(cls, source: FeedSourceConfig, max_bytes: int) -> HTTPFetchOptions:
    return cls(source.request_timeout_seconds, max_bytes, source.user_agent)


async def fetch_http_bytes(
  url: str,
  *,
  options: HTTPFetchOptions,
  etag: str | None = None,
  last_modified: str | None = None,
) -> HTTPBytesResponse:
  """Fetch one HTTP(S) resource with conditional and byte-limit mechanics."""
  headers = {"User-Agent": options.user_agent}
  if etag:
    headers["If-None-Match"] = etag
  if last_modified:
    headers["If-Modified-Since"] = last_modified

  timeout = aiohttp.ClientTimeout(total=options.timeout_seconds)
  async with (
    aiohttp.ClientSession(
      connector=AIOHTTP_CONNECTOR_GETTER(), timeout=timeout, headers=headers
    ) as session,
    session.get(url, allow_redirects=True) as response,
  ):
    response.raise_for_status()
    modified = response.headers.get("Last-Modified")
    tag = response.headers.get("ETag")
    if response.status == 304:
      body = b""
      modified = modified or last_modified
      tag = tag or etag
    else:
      try:
        body = await read_response_bytes(response, options.max_response_bytes)
      except StorageContentTooLargeError as error:
        raise ResponseBodyTooLargeError(str(error)) from error

    return HTTPBytesResponse(
      status=response.status,
      body=body,
      effective_url=str(response.url),
      etag=tag,
      last_modified=modified,
      content_type=response.headers.get("Content-Type"),
      headers={key.lower(): value for key, value in response.headers.items()},
    )


__all__ = [
  "HTTPBytesResponse",
  "HTTPFetchOptions",
  "ResponseBodyTooLargeError",
  "fetch_http_bytes",
]
