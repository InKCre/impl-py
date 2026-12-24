"""Short-lived downloads for browsers, held in this Peer process."""

from collections import OrderedDict
from dataclasses import dataclass
from secrets import token_urlsafe
import time

from app.http import get_public_http_base_url

DOWNLOAD_PATH = "/downloads"
DOWNLOAD_TTL_SECONDS = 15 * 60
_MAX_BYTES = 32 * 1024 * 1024
_MAX_FILES = 128


class DownloadError(ValueError):
  """Reason a file cannot be offered, safe to show to the requester."""


@dataclass(frozen=True)
class Download:
  body: bytes
  media_type: str
  filename: str
  expires: float


class Downloads:
  """Files whose unguessable token is the only credential needed to read them."""

  def __init__(self) -> None:
    self._files: OrderedDict[str, Download] = OrderedDict()
    self._size = 0

  def _prune(self) -> None:
    now = time.monotonic()
    while self._files:
      token, file = next(iter(self._files.items()))
      if file.expires > now:
        return
      self.discard(token)

  async def publish(self, body: bytes, media_type: str, filename: str) -> tuple[str, str]:
    """Hold a file and return its token and public link."""
    base_url = await get_public_http_base_url()
    if base_url is None:
      raise DownloadError("Set Public HTTP URL in this Peer's config to export files")
    self._prune()
    if len(self._files) >= _MAX_FILES or self._size + len(body) > _MAX_BYTES:
      raise DownloadError("Export capacity exceeded; try a smaller report or retry later")
    token = token_urlsafe(24)
    expires = time.monotonic() + DOWNLOAD_TTL_SECONDS
    self._files[token] = Download(body, media_type, filename, expires)
    self._size += len(body)
    # Access logs keep the path and omit the query, so the token stays out of them.
    return token, f"{base_url}{DOWNLOAD_PATH}?file={token}"

  def get(self, token: str) -> Download | None:
    self._prune()
    return self._files.get(token)

  def discard(self, token: str) -> None:
    file = self._files.pop(token, None)
    if file is not None:
      self._size -= len(file.body)


DOWNLOADS = Downloads()
