"""Short-lived bearer links to immutable exports on the serving Peer."""

from collections import OrderedDict
from dataclasses import dataclass
import hmac
from secrets import token_urlsafe
import time
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from .contract import FunctionError

DOWNLOAD_TTL_SECONDS = 15 * 60
_MAX_BYTES = 32 * 1024 * 1024
_MAX_FILES = 128


def validate_public_base(value: str | None) -> str | None:
  if not value:
    return None
  url = urlsplit(value)
  if (
    url.scheme not in ("https", "http")
    or not url.hostname
    or url.username is not None
    or "?" in value
    or "#" in value
    or any(char.isspace() for char in value)
  ):
    raise ValueError("MCP_PUBLIC_BASE_URL must be an absolute HTTP(S) base URL")
  return value.rstrip("/")


@dataclass(frozen=True)
class Artifact:
  body: bytes
  media_type: str
  filename: str
  expires: int


class Downloads:
  def __init__(self, sink_id: int, secret: str) -> None:
    self.path = f"/sinks/{sink_id}/extension-download"
    self._key = secret.encode()
    self._files: OrderedDict[str, Artifact] = OrderedDict()
    self._size = 0

  def _signature(self, query: bytes) -> bytes:
    return (
      hmac.digest(
        self._key,
        b"inkcre-extension-download:v1:" + self.path.encode() + b"?" + query,
        "sha256",
      )
      .hex()
      .encode()
    )

  def _prune(self) -> None:
    now = time.time()
    while self._files:
      key, artifact = next(iter(self._files.items()))
      if artifact.expires > now:
        return
      self.discard(key)

  def discard(self, key: str) -> None:
    artifact = self._files.pop(key, None)
    if artifact is not None:
      self._size -= len(artifact.body)

  def publish(
    self, origin: str, body: bytes, media_type: str, filename: str
  ) -> tuple[str, str]:
    self._prune()
    if len(self._files) >= _MAX_FILES or self._size + len(body) > _MAX_BYTES:
      raise FunctionError("Export capacity exceeded; try a smaller report or retry later")
    key = token_urlsafe(24)
    expires = int(time.time()) + DOWNLOAD_TTL_SECONDS
    self._files[key] = Artifact(body, media_type, filename, expires)
    self._size += len(body)
    query = f"file={key}&expires={expires}"
    signature = self._signature(query.encode()).decode()
    return key, f"{origin}{self.path}?{query}&sig={signature}"

  async def get(self, request: Request) -> Response:
    query, separator, signature = request.scope["query_string"].rpartition(b"&sig=")
    if (
      not separator
      or len(query) > 128
      or not hmac.compare_digest(signature, self._signature(query))
    ):
      return Response(status_code=404)
    self._prune()
    key = query.partition(b"&")[0].removeprefix(b"file=").decode("ascii")
    artifact = self._files.get(key)
    if artifact is None or artifact.expires <= time.time():
      return Response(status_code=404)
    return Response(
      artifact.body,
      media_type=artifact.media_type,
      headers={
        "Content-Disposition": f'attachment; filename="{artifact.filename}"',
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
      },
    )
