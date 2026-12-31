import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import re
from typing import Literal

import aiohttp
from lxml import etree
from yarl import URL

from inkcre_core.business.info_base.storage.http import (
  read_response_bytes,
  StorageContentTooLargeError,
)
from inkcre_core.utils.base import AIOHTTP_CONNECTOR_GETTER

from .schema import (
  WebDAVConnection,
  WebDAVError,
  WebDAVSourceConfig,
  canonical_url,
  relative_parts,
)

_DAV = "{DAV:}"
_PROPERTIES = b"""<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getetag/>
<d:getlastmodified/><d:getcontentlength/></d:prop></d:propfind>"""


def strong_etag(value: str | None) -> str | None:
  if value and re.fullmatch(r'"[^"\x00-\x20\x7f]*"', value):
    return value
  return None


@dataclass(frozen=True)
class RemoteFile:
  url: URL
  path: str
  etag: str | None
  size: int | None
  last_modified: str | None = None


def parse_listing(
  data: bytes, root: URL, directory: URL
) -> tuple[list[URL], list[RemoteFile]]:
  parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
  try:
    tree = etree.fromstring(data, parser)
  except etree.XMLSyntaxError:
    raise WebDAVError("WebDAV returned invalid XML") from None
  if tree.tag != _DAV + "multistatus" or tree.getroottree().docinfo.doctype:
    raise WebDAVError("WebDAV returned an invalid multistatus")
  children: dict[URL, bool] = {}
  folders: list[URL] = []
  files: list[RemoteFile] = []
  directory_parts = relative_parts(root, directory)
  for response in tree.findall(_DAV + "response"):
    href = response.findtext(_DAV + "href")
    if not href:
      raise WebDAVError("WebDAV response is missing its resource URL")
    props: dict[str, etree._Element] = {}
    for propstat in response.findall(_DAV + "propstat"):
      status = (propstat.findtext(_DAV + "status") or "").split()
      prop = propstat.find(_DAV + "prop")
      if len(status) >= 2 and status[1] == "200" and prop is not None:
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
    if collection:
      folders.append(url)
      continue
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
    files.append(
      RemoteFile(
        url,
        "/".join(parts),
        strong_etag(etag.text if etag is not None else None),
        size,
        modified.text if modified is not None else None,
      )
    )
  if not children.get(directory):
    raise WebDAVError("WebDAV response is missing its collection")
  return folders, files


class WebDAVClient:
  def __init__(self, config: WebDAVSourceConfig, connection: WebDAVConnection):
    self.config = config
    self.connection = connection
    self.root = URL(config.collection_url, encoded=True)
    relative_parts(URL(connection.root_url, encoded=True), self.root)
    self.session: aiohttp.ClientSession | None = None

  async def __aenter__(self):
    self.session = aiohttp.ClientSession(
      connector=AIOHTTP_CONNECTOR_GETTER(),
      timeout=aiohttp.ClientTimeout(total=self.config.request_timeout_seconds),
      headers={
        "Authorization": aiohttp.encode_basic_auth(
          self.connection.username, self.connection.password.get_secret_value()
        )
      },
    )
    return self

  async def __aexit__(self, *exc):
    if self.session is not None:
      await self.session.close()

  async def _request(
    self,
    method: Literal["PROPFIND", "GET"],
    url: URL,
    *,
    limit: int,
    headers: dict[str, str],
    data: bytes | None = None,
  ) -> tuple[bytes, str | None]:
    relative_parts(self.root, url)
    expected = 207 if method == "PROPFIND" else 200
    if self.session is None:
      raise RuntimeError("WebDAV client session is closed")
    try:
      async with self.session.request(
        method, url, headers=headers, data=data, allow_redirects=False
      ) as response:
        if response.status != expected:
          raise WebDAVError(f"WebDAV {method} rejected with HTTP {response.status}")
        content = await read_response_bytes(response, limit)
        return content, response.headers.get("ETag")
    except StorageContentTooLargeError:
      raise WebDAVError(f"WebDAV {method} response exceeds configured byte limit") from None
    except (aiohttp.ClientError, asyncio.TimeoutError):
      raise WebDAVError(f"WebDAV {method} failed") from None

  async def files(self) -> AsyncIterator[RemoteFile]:
    # DAV Depth:1 is the portable listing unit, avoiding a recursive XML response.
    remaining = [self.root]
    while remaining:
      directory = remaining.pop()
      raw, _ = await self._request(
        "PROPFIND",
        directory,
        limit=self.config.max_listing_bytes,
        headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        data=_PROPERTIES,
      )
      folders, files = parse_listing(raw, self.root, directory)
      remaining.extend(reversed(folders))
      for file in files:
        yield file

  async def get(self, file: RemoteFile) -> tuple[bytes, str | None]:
    if file.size is not None and file.size > self.config.max_file_bytes:
      raise WebDAVError("WebDAV file exceeds configured byte limit")
    headers = {"If-Match": file.etag} if file.etag else {}
    content, etag = await self._request(
      "GET",
      file.url,
      limit=self.config.max_file_bytes,
      headers=headers,
    )
    etag = strong_etag(etag)
    if file.etag and etag and file.etag != etag:
      raise WebDAVError("WebDAV file changed during collection")
    return content, etag
