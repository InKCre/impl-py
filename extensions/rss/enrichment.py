from __future__ import annotations

import asyncio
import dataclasses
import mimetypes
from typing import Literal
from urllib.parse import urlparse

from app.business.info_base.resolver import ResolverManager
from app.business.info_base.resolver.inspection import detect_media_type
from app.business.info_base.storage import StorageManager
from app.persistence.source.uow import SourceUnitOfWork, source_uow
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel

from .http import HTTPFetchOptions, fetch_http_bytes
from .reconcile import (
  CONTENT_RELATION,
  ENCLOSURE_RELATION,
  ENCLOSURE_RESOLVER_ID,
  FEED_ITEM_RESOLVER_ID,
  FEED_RELATION,
  FEED_RESOLVER_ID,
  FULL_TEXT_RELATION,
  FeedGraphIntegrityError,
  persisted_id,
)
from .schema import CanonicalEnclosure, CanonicalFeed, CanonicalFeedItem, FeedSourceConfig


@dataclasses.dataclass(frozen=True)
class MaterializationResult:
  enclosure_block_id: int
  content_block_id: int | None
  status: Literal["created", "existing"]
  resolver_id: str | None = None
  error: str | None = None


@dataclasses.dataclass(frozen=True)
class FullTextResult:
  item_block_id: int
  content_block_id: int | None
  status: Literal["created", "existing", "updated", "unavailable"]


async def _outgoing_block(
  block_id: int, content: str, uow: SourceUnitOfWork, *, missing: str
) -> BlockModel | None:
  relations = uow.graph.relations
  if hasattr(relations, "outgoing_targets"):
    rows = await relations.outgoing_targets(block_id, content)
  else:
    rows = await relations.get(block_id, include_in=False, content=content)
  if len(rows) > 1:
    raise FeedGraphIntegrityError(
      f"block {block_id} has more than one {content!r} relation"
    )
  if not rows:
    return None
  target = rows[0]
  if isinstance(target, RelationModel):  # Older hosts return the edge alone.
    target = await uow.graph.blocks.get(target.to_)
  if target is None:
    raise FeedGraphIntegrityError(missing)
  return target


async def _source_config_for_item(
  item_block_id: int,
  uow: SourceUnitOfWork,
) -> FeedSourceConfig:
  invalid_feed = f"feed item {item_block_id} references an invalid feed root"
  feed_block = await _outgoing_block(
    item_block_id, FEED_RELATION, uow, missing=invalid_feed
  )
  if feed_block is None:
    raise FeedGraphIntegrityError(f"feed item {item_block_id} has no feed relation")
  if feed_block.resolver != FEED_RESOLVER_ID:
    raise FeedGraphIntegrityError(invalid_feed)
  feed = CanonicalFeed.model_validate_json(feed_block.content)
  source = await uow.sources.get(feed.source_instance_id)
  if source is None:
    raise FeedGraphIntegrityError(
      f"feed root {feed_block.id} references a missing source instance"
    )
  return FeedSourceConfig.model_validate(source.config)


async def _source_config_for_enclosure(
  enclosure_block_id: int,
  uow: SourceUnitOfWork,
) -> FeedSourceConfig:
  owner_relations = await uow.graph.relations.get(
    enclosure_block_id, include_out=False, content=ENCLOSURE_RELATION
  )
  if len(owner_relations) != 1:
    raise FeedGraphIntegrityError(
      f"enclosure {enclosure_block_id} must have exactly one feed item owner"
    )
  return await _source_config_for_item(owner_relations[0].from_, uow)


def _extract_main_text(body: bytes, url: str) -> str | None:
  import trafilatura

  extracted = trafilatura.extract(
    body,
    url=url,
    include_comments=False,
    include_tables=True,
    output_format="txt",
  )
  if extracted is None:
    return None
  normalized = extracted.strip()
  return normalized or None


@dataclasses.dataclass
class FullTextEnrichmentService:
  """Read through a predicted miss, and never reuse a page after a fetch."""

  items: list[tuple[int, bool]] = dataclasses.field(default_factory=list)
  _gaps: set[int] | None = dataclasses.field(default=None, init=False)
  _rows: dict[int, tuple[str, str, tuple[int | None, ...]]] = dataclasses.field(
    default_factory=dict, init=False
  )

  async def _read(
    self, index: int, uow: SourceUnitOfWork
  ) -> tuple[str, str, tuple[int | None, ...]] | None:
    blocks = uow.graph.blocks
    item_id, _ = self.items[index]
    if not hasattr(blocks, "content_with_outgoing_ids"):
      block = await blocks.get(item_id)
      if block is None:
        return None
      links = await uow.graph.relations.get(
        item_id, include_in=False, content=FULL_TEXT_RELATION
      )
      return block.resolver, block.content, tuple(edge.to_ for edge in links)

    if item_id not in self._rows:
      if self._gaps is None:
        ids = [key for key, refresh in self.items if not refresh]
        self._gaps = (
          await blocks.without_outgoing_ids(ids, FULL_TEXT_RELATION)
          if len(ids) > 1
          else set()
        )
      page: list[int] = []
      for key, refresh in self.items[index : index + 128]:
        page.append(key)
        if refresh or key in self._gaps:
          break
      self._rows = await blocks.content_with_outgoing_ids(page, FULL_TEXT_RELATION)
    return self._rows.pop(item_id, None)

  @classmethod
  async def materialize(
    cls,
    item_block_id: int,
    *,
    refresh: bool = False,
    require_enabled: bool = False,
  ) -> FullTextResult:
    return await cls([(item_block_id, refresh)]).materialize_item(
      0, require_enabled=require_enabled
    )

  async def materialize_item(
    self, index: int, *, require_enabled: bool = False
  ) -> FullTextResult:
    item_block_id, refresh = self.items[index]
    async with source_uow() as uow:
      row = await self._read(index, uow)
      if row is None or row[0] != FEED_ITEM_RESOLVER_ID:
        raise LookupError(f"feed item block {item_block_id} not found")
      _, content, links = row
      item = CanonicalFeedItem.model_validate_json(content)
      if len(links) > 1:
        raise FeedGraphIntegrityError(
          f"block {item_block_id} has more than one {FULL_TEXT_RELATION!r} relation"
        )
      if links and not refresh:
        return FullTextResult(item_block_id, links[0], "existing")
      # A link can disappear since the gap scan. Recheck later articles after I/O.
      self._rows.clear()
      source_config = await _source_config_for_item(item_block_id, uow)

    if require_enabled and not source_config.fetch_full_text:
      return FullTextResult(item_block_id, None, "unavailable")
    if item.alternate_url is None:
      return FullTextResult(item_block_id, None, "unavailable")
    response = await fetch_http_bytes(
      item.alternate_url,
      options=HTTPFetchOptions(
        timeout_seconds=source_config.request_timeout_seconds,
        max_response_bytes=source_config.max_article_bytes,
        user_agent=source_config.user_agent,
      ),
    )
    text = await asyncio.to_thread(_extract_main_text, response.body, item.alternate_url)
    if text is None:
      return FullTextResult(item_block_id, None, "unavailable")

    async with source_uow() as uow:
      locked = await uow.graph.blocks.get(item_block_id, lock=True)
      if locked is None or locked.resolver != FEED_ITEM_RESOLVER_ID:
        raise FeedGraphIntegrityError(
          f"block {item_block_id} no longer has its expected resolver"
        )
      invalid_text = f"full_text relation from item {item_block_id} targets invalid content"
      content_block = await _outgoing_block(
        item_block_id, FULL_TEXT_RELATION, uow, missing=invalid_text
      )
      if content_block is not None:
        if content_block.resolver != "core.text.v1":
          raise FeedGraphIntegrityError(invalid_text)
        if refresh and content_block.content != text:
          content_block.content = text
          status = "updated"
        else:
          status = "existing"
      else:
        content_block = await uow.graph.blocks.create(
          BlockForm(resolver="core.text.v1", content=text),
        )
        await uow.graph.relations.create(
          item_block_id,
          persisted_id(content_block),
          FULL_TEXT_RELATION,
        )
        status = "created"
      return FullTextResult(item_block_id, persisted_id(content_block), status)


def select_enclosure_resolver(
  enclosure: CanonicalEnclosure,
  *,
  observed_content_type: str | None,
  body: bytes,
) -> str:
  """Apply the protocol-specific evidence ladder, then explicit file fallback."""
  first, second = enclosure.declared_media_type, observed_content_type
  if enclosure.family == "atom":
    first, second = second, first
  filename_type = mimetypes.guess_type(urlparse(enclosure.url).path)[0]
  for candidate in (first, second, filename_type, detect_media_type(body)):
    if (resolver := ResolverManager.match_media_type(candidate)) is not None:
      return resolver
  return "core.file.v1"


class EnclosureMaterializationService:
  """Download one enclosure and create at most one semantic storage child."""

  @staticmethod
  async def _existing_content(
    enclosure_block_id: int, uow: SourceUnitOfWork
  ) -> MaterializationResult | None:
    child = await _outgoing_block(
      enclosure_block_id,
      CONTENT_RELATION,
      uow,
      missing=f"enclosure {enclosure_block_id} content child is missing",
    )
    if child is None:
      return None
    return MaterializationResult(
      enclosure_block_id, persisted_id(child), "existing", child.resolver
    )

  @classmethod
  async def materialize(
    cls,
    enclosure_block_id: int | BlockModel,
    *,
    target_storage_id: int,
  ) -> MaterializationResult:
    async with source_uow() as uow:
      if isinstance(enclosure_block_id, BlockModel):
        block = enclosure_block_id
        enclosure_block_id = persisted_id(block)
      else:
        block = await uow.graph.blocks.get(enclosure_block_id)
      if block is None or block.resolver != ENCLOSURE_RESOLVER_ID:
        raise LookupError(f"enclosure block {enclosure_block_id} not found")
      enclosure = CanonicalEnclosure.model_validate_json(block.content)
      existing = await cls._existing_content(enclosure_block_id, uow)
      if existing is not None:
        return existing
      source_config = await _source_config_for_enclosure(enclosure_block_id, uow)
      storage = await StorageManager.resolve_write_target(
        target_storage_id, uow.graph.storage
      )

    response = await fetch_http_bytes(
      enclosure.url,
      options=HTTPFetchOptions(
        timeout_seconds=source_config.request_timeout_seconds,
        max_response_bytes=source_config.max_enclosure_bytes,
        user_agent=source_config.user_agent,
      ),
    )
    resolver_id = select_enclosure_resolver(
      enclosure,
      observed_content_type=response.content_type,
      body=response.body,
    )

    async with storage.prepare_write(response.body) as write_pointer, source_uow() as uow:
      locked = await uow.graph.blocks.get(enclosure_block_id, lock=True)
      if locked is None or locked.resolver != ENCLOSURE_RESOLVER_ID:
        raise FeedGraphIntegrityError(
          f"block {enclosure_block_id} no longer has its expected resolver"
        )
      existing = await cls._existing_content(enclosure_block_id, uow)
      if existing is not None:
        return existing
      pointer = await write_pointer(uow.graph.storage)
      content_block = await uow.graph.blocks.create(
        BlockForm(
          resolver=resolver_id,
          storage=storage.storage_id,
          content=pointer,
        ),
      )
      await uow.graph.relations.create(
        enclosure_block_id,
        persisted_id(content_block),
        CONTENT_RELATION,
      )
      return MaterializationResult(
        enclosure_block_id,
        persisted_id(content_block),
        "created",
        resolver_id,
      )


__all__ = [
  "EnclosureMaterializationService",
  "FullTextEnrichmentService",
  "FullTextResult",
  "MaterializationResult",
  "select_enclosure_resolver",
]
