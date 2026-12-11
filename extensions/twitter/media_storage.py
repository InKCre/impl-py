"""Explicit storage of a captured Twitter image or MP4."""

from __future__ import annotations

import re
from typing import Annotated, Literal
from urllib.parse import SplitResult, parse_qs, urlsplit

import aiohttp
import fastapi
import pydantic
from sqlalchemy.exc import NoResultFound

from app.business.peer import PeerHTTPInbound
from app.middleware import require_peer_jwt
from inkcre_core.business.info_base.resolver.inspection import detect_media_type
from inkcre_core.business.info_base.storage import (
  StorageManager,
  StorageContentTooLargeError,
)
from inkcre_core.business.info_base.storage.http import (
  DEFAULT_MAX_RESPONSE_BYTES,
  read_response_bytes,
)
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.utils.base import AIOHTTP_CONNECTOR_GETTER

from .archive_session import SESSION_USE_CLAIM
from .model import TwitterMedia
from .reconcile import MEDIA_RESOLVER, _block_id


MEDIA_MATERIALIZE_INBOUND = PeerHTTPInbound(
  "extensions.twitter.media.materialize.v1", "POST", "/twitter/media/materialize"
)
_CONTENT_RELATION = "content"
_IMAGE_RESOLVER = "core.image.v1"
_VIDEO_RESOLVER = "core.video.v1"
_IMAGE_FORMATS = {"jpg", "jpeg", "png", "webp", "gif"}
_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


class MaterializeMediaRequest(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  media_block_id: int = pydantic.Field(strict=True, gt=0, lt=2**31)
  target_storage_id: int = pydantic.Field(strict=True, ge=-(2**31), lt=2**31)


class MaterializeMediaResult(pydantic.BaseModel):
  content_block_id: int
  storage_id: int
  status: Literal["created", "existing"]


def _cdn_url(url: str, host: str) -> SplitResult | None:
  if not re.fullmatch(r"[!-~]+", url) or "\\" in url or "#" in url:
    return None
  try:
    parsed = urlsplit(url)
  except ValueError:
    return None
  if parsed.scheme != "https" or parsed.netloc.lower() not in (host, f"{host}:443"):
    return None
  return parsed


def _photo_url(url: str) -> bool:
  parsed = _cdn_url(url, "pbs.twimg.com")
  if parsed is None:
    return False
  media_path = re.fullmatch(r"/media/[\w-]+(?:\.([a-z]+))?", parsed.path)
  if media_path is None:
    return False
  formats = parse_qs(parsed.query).get("format", [])
  if formats:
    return len(formats) == 1 and formats[0] in _IMAGE_FORMATS
  return media_path[1] in _IMAGE_FORMATS


def _mp4_url(url: str) -> bool:
  parsed = _cdn_url(url, "video.twimg.com")
  return parsed is not None and bool(re.fullmatch(r"/(?:[\w-]+/)*[\w-]+\.mp4", parsed.path))


def _download_url(media: TwitterMedia) -> str | None:
  if media.type == "photo" and _photo_url(media.url):
    return media.url
  if media.type != "photo" and media.video is not None:
    variant = max(
      (
        variant
        for variant in media.video.variants
        if variant.type == "video/mp4" and _mp4_url(variant.url)
      ),
      key=lambda variant: variant.bitrate if variant.bitrate is not None else -1,
      default=None,
    )
    if variant is not None:
      return variant.url
  return None


async def _fetch_media(url: str, resolver: str) -> bytes:
  try:
    async with aiohttp.ClientSession(
      connector=AIOHTTP_CONNECTOR_GETTER(),
      timeout=aiohttp.ClientTimeout(total=30),
      auto_decompress=False,
      headers={"Accept-Encoding": "identity"},
    ) as session:
      async with session.get(url, allow_redirects=False) as response:
        if response.status != 200:
          raise fastapi.HTTPException(502, "X CDN did not return a complete media file")
        body = await read_response_bytes(response, DEFAULT_MAX_RESPONSE_BYTES)
  except StorageContentTooLargeError as error:
    raise fastapi.HTTPException(413, "X media exceeds the download size limit") from error
  except TimeoutError as error:
    raise fastapi.HTTPException(504, "X CDN request timed out") from error
  except aiohttp.ClientError as error:
    raise fastapi.HTTPException(502, "X CDN request failed") from error

  expected = _IMAGE_MIME_TYPES if resolver == _IMAGE_RESOLVER else {"video/mp4"}
  if detect_media_type(body) not in expected:
    raise fastapi.HTTPException(502, "X CDN response has an unsupported media format")
  return body


async def _read_media(
  uow: GraphUnitOfWork, block_id: int, *, lock: bool = False
) -> TwitterMedia:
  block = await uow.blocks.get(block_id, lock=lock)
  if block is None or block.resolver != MEDIA_RESOLVER:
    raise fastapi.HTTPException(404, "Twitter media Block not found")
  try:
    return TwitterMedia.model_validate_json(block.content)
  except pydantic.ValidationError as error:
    raise fastapi.HTTPException(422, "Twitter media metadata is unavailable") from error


async def _existing_content(
  uow: GraphUnitOfWork, block_id: int, resolver: str
) -> MaterializeMediaResult | None:
  for relation in await uow.relations.get(
    block_id, include_in=False, include_out=True, content=_CONTENT_RELATION
  ):
    child = await uow.blocks.get(relation.to_)
    if child is None or child.resolver != resolver or child.storage is None:
      continue
    # Old archive content children can point back to the CDN via HTTP Storage.
    storage = await uow.storage.get(child.storage)
    if storage.type != "http":
      return MaterializeMediaResult(
        content_block_id=relation.to_, storage_id=child.storage, status="existing"
      )
  return None


async def save_captured_media(
  block_id: int, target_storage_id: int
) -> MaterializeMediaResult:
  async with graph_uow() as uow:
    media = await _read_media(uow, block_id)
    resolver = _IMAGE_RESOLVER if media.type == "photo" else _VIDEO_RESOLVER
    existing = await _existing_content(uow, block_id, resolver)
    if existing is not None:
      return existing
    url = _download_url(media)
    if url is None:
      raise fastapi.HTTPException(422, "No supported X CDN image or MP4 was captured")
    try:
      storage = await StorageManager.resolve_write_target(target_storage_id, uow.storage)
    except (LookupError, NoResultFound, ValueError) as error:
      raise fastapi.HTTPException(
        409, "Selected Storage is unavailable for writes"
      ) from error

  content = await _fetch_media(url, resolver)

  async with storage.prepare_write(content) as write_pointer, graph_uow() as uow:
    latest = await _read_media(uow, block_id, lock=True)
    if latest.type != media.type:
      raise fastapi.HTTPException(409, "Twitter media changed during download. Try again")
    existing = await _existing_content(uow, block_id, resolver)
    if existing is not None:
      return existing
    if _download_url(latest) != url:
      raise fastapi.HTTPException(409, "Twitter media changed during download. Try again")
    pointer = await write_pointer(uow.storage)
    child = await uow.blocks.create(
      BlockForm(storage=storage.storage_id, resolver=resolver, content=pointer)
    )
    child_id = _block_id(child)
    await uow.relations.create(block_id, child_id, _CONTENT_RELATION)
    return MaterializeMediaResult(
      content_block_id=child_id, storage_id=storage.storage_id, status="created"
    )


def register_media_route(router: fastapi.APIRouter) -> None:
  @router.post("/media/materialize")
  async def materialize_media(
    body: MaterializeMediaRequest,
    claims: Annotated[dict, fastapi.Depends(require_peer_jwt)],
  ) -> MaterializeMediaResult:
    if SESSION_USE_CLAIM in claims:
      raise fastapi.HTTPException(401, "An ordinary Peer JWT is required")
    return await save_captured_media(body.media_block_id, body.target_storage_id)
