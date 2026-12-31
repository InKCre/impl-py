from base64 import b64encode
import re

import aiohttp
from yarl import URL

from inkcre_core.database_contract.storage import WebDAVStorageConfig as WebDAVStorageConfig

from .remote import RemoteHTTPStorage


class WebDAVStorage(
  RemoteHTTPStorage[WebDAVStorageConfig], stg_type="webdav", config_cls=WebDAVStorageConfig
):
  """WebDAV collection for deployment-owned binary content."""

  def _update_condition(self, response: aiohttp.ClientResponse) -> str:
    etag = response.headers.get("ETag", "")
    if not re.fullmatch(r'"[^\x00-\x20\x7f"]*"', etag):
      raise OSError("WebDAV storage HEAD response must include a strong ETag for update")
    return etag

  def _authorize(
    self, method: str, url: URL, headers: dict[str, str], content: bytes | None
  ) -> None:
    credentials = f"{self._config.username}:{self._config.password.get_secret_value()}"
    headers["Authorization"] = "Basic " + b64encode(credentials.encode()).decode("ascii")
