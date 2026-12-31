from __future__ import annotations

from collections import defaultdict, deque
import dataclasses
from typing import Literal

from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.persistence.source.uow import source_uow
from app.schemas.info_base import BlockForm, BlockModel, row_id as persisted_id
from app.schemas.info_base.relation import RelationCreateForm

from .schema import CanonicalEnclosure, CanonicalFeed, CanonicalFeedItem


FEED_RESOLVER_ID = "extensions.rss.feed.v1"
FEED_ITEM_RESOLVER_ID = "extensions.rss.feed_item.v1"
ENCLOSURE_RESOLVER_ID = "extensions.rss.enclosure.v1"

FEED_RELATION = "feed"
ENCLOSURE_RELATION = "enclosure"
FULL_TEXT_RELATION = "full_text"
CONTENT_RELATION = "content"


class FeedGraphIntegrityError(RuntimeError):
  """Persisted exact RSS graph facts are ambiguous or malformed."""


@dataclasses.dataclass(frozen=True)
class ReconcileResult:
  block_id: int
  action: Literal["created", "updated", "unchanged"]


async def lock_root(uow: GraphUnitOfWork, block_id: int, expected: str) -> None:
  if await uow.blocks.lock_resolver(block_id) != expected:
    if expected == FEED_RESOLVER_ID:
      raise FeedGraphIntegrityError(f"feed {block_id} does not exist")
    raise FeedGraphIntegrityError(f"block {block_id} no longer has its expected resolver")


def _replace_content(block: BlockModel, content: str) -> Literal["updated", "unchanged"]:
  # These rows belong to the active unit of work. Let it flush changes together.
  if block.content == content:
    return "unchanged"
  block.content = content
  return "updated"


@dataclasses.dataclass(frozen=True, slots=True)
class ItemMetadata:
  identity: tuple[str, str] | None
  alternate_url: str | None


class FeedGraphReconciler:
  """Own graph reconciliation mechanics without owning source policy."""

  @classmethod
  async def reconcile_feed(cls, canonical: CanonicalFeed) -> ReconcileResult:
    async with source_uow() as source_work:
      source = await source_work.sources.get(canonical.source_instance_id, lock=True)
      if source is None:
        raise FeedGraphIntegrityError("feed Source does not exist")
      uow = source_work.graph
      matches: list[BlockModel] = []
      for block in await uow.blocks.get_by_resolvers((FEED_RESOLVER_ID,)):
        try:
          candidate = CanonicalFeed.model_validate_json(block.content)
        except ValueError as error:
          raise FeedGraphIntegrityError(
            f"feed block {block.id} has invalid canonical content"
          ) from error
        if candidate.identity() == canonical.identity():
          matches.append(block)
      if len(matches) > 1:
        raise FeedGraphIntegrityError(
          f"feed identity {canonical.identity()!r} has multiple exact roots"
        )

      content = canonical.model_dump_json()
      if matches:
        feed = matches[0]
        return ReconcileResult(persisted_id(feed), _replace_content(feed, content))
      feed = await uow.blocks.create(BlockForm(resolver=FEED_RESOLVER_ID, content=content))
      return ReconcileResult(persisted_id(feed), "created")

  @staticmethod
  async def _find_item(
    feed_block_id: int,
    canonical: CanonicalFeedItem,
    uow: GraphUnitOfWork,
    by_digest: dict[str, ItemMetadata],
  ) -> tuple[BlockModel, ItemMetadata] | None:
    identity = canonical.identity()
    if identity is None:
      return None

    # Membership can change between item commits. Skip only validated non-matches.
    other = [key for key, item in by_digest.items() if item.identity != identity]
    candidates = await uow.relations.related_blocks(
      feed_block_id,
      FEED_RELATION,
      outgoing=False,
      exclude_revisions=(FEED_ITEM_RESOLVER_ID, other),
    )
    matches: list[tuple[BlockModel, ItemMetadata]] = []
    for link, block in candidates:
      if block is None or block.resolver != FEED_ITEM_RESOLVER_ID:
        raise FeedGraphIntegrityError(
          f"feed relation {link} does not originate at an exact item root"
        )
      digest = uow.relations.content_revision(block.content)
      if digest not in by_digest:
        try:
          item = CanonicalFeedItem.model_validate_json(block.content)
        except ValueError as error:
          raise FeedGraphIntegrityError(
            f"feed item block {block.id} has invalid canonical content"
          ) from error
        by_digest[digest] = ItemMetadata(item.identity(), item.alternate_url)
      metadata = by_digest[digest]
      if metadata.identity == identity:
        matches.append((block, metadata))
    if len(matches) > 1:
      raise FeedGraphIntegrityError(
        f"feed {feed_block_id} has duplicate exact item identity {identity!r}"
      )
    return matches[0] if matches else None

  @staticmethod
  async def _reconcile_enclosures(
    item_block_id: int,
    existing: tuple[tuple[int, BlockModel | None], ...],
    canonical_enclosures: tuple[CanonicalEnclosure, ...],
    uow: GraphUnitOfWork,
  ) -> None:
    by_url: defaultdict[str, deque[tuple[int, BlockModel]]] = defaultdict(deque)
    for link, block in existing:
      if block is None or block.resolver != ENCLOSURE_RESOLVER_ID:
        raise FeedGraphIntegrityError(
          f"enclosure relation {link} does not target exact metadata"
        )
      try:
        persisted = CanonicalEnclosure.model_validate_json(block.content)
      except ValueError as error:
        raise FeedGraphIntegrityError(
          f"enclosure block {block.id} has invalid canonical content"
        ) from error
      by_url[persisted.url].append((link, block))

    missing: list[BlockForm] = []
    for canonical in canonical_enclosures:
      content = canonical.model_dump_json()
      if candidates := by_url.get(canonical.url):
        _, block = candidates.popleft()
        _replace_content(block, content)
      else:
        missing.append(BlockForm(resolver=ENCLOSURE_RESOLVER_ID, content=content))

    created = await uow.blocks.create_many(missing)
    await uow.relations.create_many(
      RelationCreateForm(
        from_block_id=item_block_id,
        to_block_id=persisted_id(block),
        content=ENCLOSURE_RELATION,
      )
      for block in created
    )
    await uow.relations.delete_many(
      [link for remaining in by_url.values() for link, _ in remaining]
    )

  @classmethod
  async def reconcile_item(
    cls,
    feed_block_id: int,
    canonical: CanonicalFeedItem,
    enclosures: tuple[CanonicalEnclosure, ...],
    *,
    by_digest: dict[str, ItemMetadata] | None = None,
  ) -> ReconcileResult:
    """Reconcile one item primary graph in its own serializable feed scope."""
    async with graph_uow() as uow:
      await lock_root(uow, feed_block_id, FEED_RESOLVER_ID)
      match = await cls._find_item(
        feed_block_id, canonical, uow, by_digest if by_digest is not None else {}
      )
      content = canonical.model_dump_json()
      if match is None:
        item = await uow.blocks.create(
          BlockForm(resolver=FEED_ITEM_RESOLVER_ID, content=content),
        )
        item_id = persisted_id(item)
        await uow.relations.create(item_id, feed_block_id, FEED_RELATION)
        existing = ()
        action = "created"
      else:
        item, previous = match
        item_id = persisted_id(item)
        if previous.alternate_url != canonical.alternate_url:
          # A new address does not own the old page, even when the fetch fails.
          await lock_root(uow, item_id, FEED_ITEM_RESOLVER_ID)
          for link in await uow.relations.get_outgoing_many(
            [item_id], content=FULL_TEXT_RELATION, lock=True
          ):
            link.content = "previous_full_text"
        action = _replace_content(item, content)
        existing = await uow.relations.related_blocks(item_id, ENCLOSURE_RELATION)

      if by_digest is not None and action != "unchanged":
        by_digest[uow.relations.content_revision(content)] = ItemMetadata(
          canonical.identity(), canonical.alternate_url
        )
      if enclosures or existing:
        await cls._reconcile_enclosures(item_id, existing, enclosures, uow)
      return ReconcileResult(item_id, action)


__all__ = [
  "CONTENT_RELATION",
  "ENCLOSURE_RELATION",
  "ENCLOSURE_RESOLVER_ID",
  "FEED_ITEM_RESOLVER_ID",
  "FEED_RELATION",
  "FEED_RESOLVER_ID",
  "FULL_TEXT_RELATION",
  "FeedGraphIntegrityError",
  "FeedGraphReconciler",
  "ReconcileResult",
]
