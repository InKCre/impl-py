import asyncio
from collections.abc import AsyncIterator, AsyncIterable, AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic

import aiohttp
from lxml import etree
from yarl import URL

from inkcre_core.business.info_base.storage.http import (
  read_response_bytes,
  StorageContentTooLargeError,
)
from inkcre_core.libs.obsrv.telemetry import emit_event
from inkcre_core.schemas.info_base.read_failure import ReadFailure
from inkcre_core.utils.base import AIOHTTP_CONNECTOR_GETTER

from inkcre_core.business.info_base.read_failure import read_failure_reason
from inkcre_core.business.info_base.storage.dav import (
  WebDAVError,
  canonical_url,
  relative_parts,
  resource_url,
  strong_etag,
  load_connection,
)
from .schema import WebDAVSourceConfig

_DAV = "{DAV:}"
_PROPERTIES = b"""<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getetag/>
<d:getcontenttype/><d:getlastmodified/><d:getcontentlength/></d:prop></d:propfind>"""


@dataclass(frozen=True)
class Resource:
  path: str
  etag: str | None
  size: int | None
  last_modified: str | None = None
  media_type: str | None = None

  @property
  def directory(self) -> bool:
    return self.path.endswith("/")


def parse_listing(data: bytes, root: URL, directory: URL) -> list[Resource]:
  parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
  try:
    tree = etree.fromstring(data, parser)
  except etree.XMLSyntaxError:
    raise WebDAVError("WebDAV returned invalid XML") from None
  if tree.tag != _DAV + "multistatus" or tree.getroottree().docinfo.doctype:
    raise WebDAVError("WebDAV returned an invalid multistatus")
  children: dict[URL, bool] = {}
  entries: list[Resource] = []
  directory_parts = relative_parts(root, directory)
  for response in tree.findall(_DAV + "response"):
    href = response.findtext(_DAV + "href")
    if not href:
      raise WebDAVError("WebDAV response is missing its resource URL")
    status = (response.findtext(_DAV + "status") or "").split()
    if status and status[1:2] != ["200"]:
      raise WebDAVError("WebDAV incomplete listing: HTTP " + _status(status))
    props: dict[str, etree._Element] = {}
    for propstat in response.findall(_DAV + "propstat"):
      status = (propstat.findtext(_DAV + "status") or "").split()
      prop = propstat.find(_DAV + "prop")
      if status[1:2] not in (["200"], ["404"]):
        raise WebDAVError("WebDAV incomplete properties: HTTP " + _status(status))
      if status[1] == "200" and prop is not None:
        props.update({item.tag: item for item in prop})
    kind = props.get(_DAV + "resourcetype")
    if kind is None:
      raise WebDAVError("WebDAV did not return resource type")
    collection = kind.find(_DAV + "collection") is not None
    if href.startswith("/") and not href.startswith("//"):
      href = str(directory.origin()) + href
    url = canonical_url(href, collection=collection)
    parts = relative_parts(root, url)
    if url in children:
      raise WebDAVError("WebDAV returned a duplicate resource")
    children[url] = collection
    if url == directory:
      if not collection:
        raise WebDAVError("Expected a WebDAV collection")
      continue
    if len(parts) != len(directory_parts) + 1 or parts[:-1] != directory_parts:
      raise WebDAVError("WebDAV returned a resource outside the requested directory")
    size_prop = props.get(_DAV + "getcontentlength")
    size = None
    if size_prop is not None and size_prop.text:
      try:
        size = int(size_prop.text)
        if size < 0:
          raise ValueError
      except ValueError:
        raise WebDAVError("WebDAV returned an invalid content length") from None
    etag = props.get(_DAV + "getetag")
    modified = props.get(_DAV + "getlastmodified")
    mime = props.get(_DAV + "getcontenttype")
    entries.append(
      Resource(
        "/".join(parts) + ("/" if collection else ""),
        strong_etag(etag.text if etag is not None else None),
        size,
        modified.text if modified is not None else None,
        mime.text if mime is not None else None,
      )
    )
  if not children.get(directory):
    raise WebDAVError("WebDAV response is missing its collection")
  return entries


def _status(status: Sequence[str]) -> str:
  return (
    status[1]
    if len(status) > 1 and len(status[1]) == 3 and status[1].isdigit()
    else "unknown"
  )


class WebDAVRequestError(WebDAVError):
  def __init__(self, method: str, status: int):
    self.status = status
    super().__init__(f"WebDAV {method} rejected with HTTP {status}")


_RECONNECT_DELAYS = (0.2, 0.5, 1.0)


def _exchange(
  method: str,
  stage: str,
  outcome: str,
  *,
  result: Exception | int,
  started: float | None = None,
) -> None:
  # Do not send URLs, response text or exception messages to telemetry.
  details: dict[str, str | int] = {
    "http.request.method": method,
    "operation": stage,
    "outcome": outcome,
  }
  if isinstance(result, Exception):
    details["error.type"] = type(result).__name__
    details["reason"] = read_failure_reason(result)
  else:
    details["http.response.status_code"] = result
  if started is not None:
    details["duration_ms"] = int((monotonic() - started) * 1000)
  emit_event("webdav.exchange", details)


async def _send(
  request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
) -> aiohttp.ClientResponse:
  """Decide replay before aiohttp can retry PUT/DELETE on a dropped connection."""
  # GET has no body and our PROPFIND payload is immutable. A write can have
  # succeeded remotely even if no response reached us. Never replay it.
  delays = iter(_RECONNECT_DELAYS if request.method in {"PROPFIND", "GET"} else ())
  started = monotonic()
  retried = False
  while True:
    try:
      response = await handler(request)
    except (aiohttp.ClientError, ConnectionError, TimeoutError) as error:
      reason = read_failure_reason(error)
      delay = next(delays, None) if reason == ReadFailure.CONNECTION else None
      _exchange(
        request.method,
        "response_headers",
        "retry" if delay is not None else "error",
        result=error,
        started=started,
      )
      if delay is None:
        raise WebDAVError(f"WebDAV {request.method} failed: {reason}") from None
      retried = True
      await asyncio.sleep(delay)
    else:
      if retried:
        _exchange(
          request.method,
          "response_headers",
          "reconnected",
          result=response.status,
          started=started,
        )
      return response


class WebDAVClient:
  def __init__(self, config: WebDAVSourceConfig):
    self.config = config
    self.root = URL(config.collection_url, encoded=True)
    self.connection = load_connection(config.connection_id, config.collection_url)
    self.session: aiohttp.ClientSession | None = None

  async def __aenter__(self):
    self.session = aiohttp.ClientSession(
      connector=AIOHTTP_CONNECTOR_GETTER(),
      timeout=aiohttp.ClientTimeout(
        total=None,
        connect=self.config.request_timeout_seconds,
        sock_read=self.config.request_timeout_seconds,
      ),
      headers={"Authorization": self.connection.authorization()},
      auto_decompress=False,
      middlewares=(_send,),
    )
    return self

  async def __aexit__(self, *exc):
    if self.session is not None:
      await self.session.close()

  def url(self, path: str) -> URL:
    if path and self.config.excludes(path):
      raise WebDAVError("WebDAV path is excluded")
    return resource_url(self.root, path)

  @asynccontextmanager
  async def request(
    self,
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    data: bytes | AsyncIterable[bytes] | None = None,
  ) -> AsyncGenerator[aiohttp.ClientResponse, None]:
    if self.session is None:
      raise RuntimeError("WebDAV client session is closed")
    stage = "response_headers"
    try:
      async with self.session.request(
        method,
        self.url(path),
        headers={"Accept-Encoding": "identity", **headers},
        data=data,
        allow_redirects=False,
        timeout=(
          aiohttp.ClientTimeout(total=self.config.request_timeout_seconds)
          if method == "PROPFIND"
          else self.session.timeout
        ),
      ) as response:
        if method == "PROPFIND":
          success = response.status == 207
        elif method == "GET":
          success = response.status == 200
        else:
          success = response.status in (200, 201, 204)
        if not success:
          _exchange(method, stage, "error", result=response.status)
          raise WebDAVRequestError(method, response.status)
        stage = "response_body"
        yield response
    except (aiohttp.ClientError, TimeoutError) as error:
      reason = read_failure_reason(error)
      _exchange(method, stage, "error", result=error)
      raise WebDAVError(f"WebDAV {method} failed: {reason}") from None

  async def list_directory(self, path: str) -> list[Resource]:
    async with self.request(
      "PROPFIND",
      path,
      headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
      data=_PROPERTIES,
    ) as response:
      try:
        raw = await read_response_bytes(response, self.config.max_listing_bytes)
      except StorageContentTooLargeError:
        raise WebDAVError("WebDAV listing exceeds configured byte limit") from None
    entries = parse_listing(raw, self.root, self.url(path))
    return [entry for entry in entries if not self.config.excludes(entry.path)]

  async def walk(self) -> AsyncIterator[list[Resource]]:
    # Keep one connection pool per scan. Bound both in-flight listings and parsed XML.
    pending = [""]
    while pending:
      batch = pending[-4:]
      del pending[-4:]
      for result in await asyncio.gather(
        *(self.list_directory(path) for path in batch), return_exceptions=True
      ):
        if isinstance(result, BaseException):
          raise result
        pending.extend(entry.path for entry in result if entry.directory)
        yield result
