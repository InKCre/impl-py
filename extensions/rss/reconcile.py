from __future__ import annotations

from collections import defaultdict, deque
import dataclasses
from hashlib import sha256
from typing import Literal

from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.persistence.source.uow import source_uow
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationCreateForm, RelationModel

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
  alternate_url_changed: bool = False


def persisted_id(block: BlockModel) -> int:
  if block.id is None:
    raise RuntimeError("Persisted block is missing its database ID")
  return block.id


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
    candidates: list[tuple[int | None, int | None]]
    if by_digest and hasattr(uow.relations, "incoming_source_digests"):
      revisions = await uow.relations.incoming_source_digests(feed_block_id, FEED_RELATION)
      candidates = [
        (link, source)
        for link, source, resolver, digest in revisions
        if resolver != FEED_ITEM_RESOLVER_ID
        or digest is None
        or digest not in by_digest
        or by_digest[digest].identity == identity
      ]
    else:
      relations = await uow.relations.get(
        feed_block_id, include_out=False, content=FEED_RELATION
      )
      candidates = [(r.id, r.from_) for r in relations]

    sources = {source for _, source in candidates if source is not None}
    blocks = {b.id: b for b in await uow.blocks.get_many(sources)}
    matches: list[tuple[BlockModel, ItemMetadata]] = []
    for link, source in candidates:
      block = blocks.get(source)
      if block is None or block.resolver != FEED_ITEM_RESOLVER_ID:
        raise FeedGraphIntegrityError(
          f"feed relation {link} does not originate at an exact item root"
        )
      digest = sha256(block.content.encode()).hexdigest()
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
    existing_relations: tuple[RelationModel, ...],
    canonical_enclosures: tuple[CanonicalEnclosure, ...],
    uow: GraphUnitOfWork,
  ) -> None:
    blocks = {
      block.id: block
      for block in await uow.blocks.get_many(tuple(r.to_ for r in existing_relations))
    }
    by_url: defaultdict[str, deque[RelationModel]] = defaultdict(deque)
    for relation in existing_relations:
      block = blocks.get(relation.to_)
      if block is None or block.resolver != ENCLOSURE_RESOLVER_ID:
        raise FeedGraphIntegrityError(
          f"enclosure relation {relation.id} does not target exact metadata"
        )
      try:
        persisted = CanonicalEnclosure.model_validate_json(block.content)
      except ValueError as error:
        raise FeedGraphIntegrityError(
          f"enclosure block {block.id} has invalid canonical content"
        ) from error
      by_url[persisted.url].append(relation)

    missing: list[BlockForm] = []
    for canonical in canonical_enclosures:
      content = canonical.model_dump_json()
      if candidates := by_url.get(canonical.url):
        _replace_content(blocks[candidates.popleft().to_], content)
      else:
        missing.append(BlockForm(resolver=ENCLOSURE_RESOLVER_ID, content=content))

    created = await uow.blocks.create_many(missing)
    await uow.relations.create_many(
      RelationCreateForm(
        from_=item_block_id, to_=persisted_id(block), content=ENCLOSURE_RELATION
      )
      for block in created
    )
    await uow.relations.delete_many(
      [r.id for remaining in by_url.values() for r in remaining if r.id is not None]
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
      feed = await uow.blocks.get(feed_block_id, lock=True)
      if feed is None or feed.resolver != FEED_RESOLVER_ID:
        raise FeedGraphIntegrityError(f"feed {feed_block_id} does not exist")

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
        alternate_url_changed = True
      else:
        item, previous = match
        item_id = persisted_id(item)
        action = _replace_content(item, content)
        existing = await uow.relations.get(
          item_id, include_in=False, content=ENCLOSURE_RELATION
        )
        alternate_url_changed = previous.alternate_url != canonical.alternate_url

      if enclosures or existing:
        await cls._reconcile_enclosures(item_id, existing, enclosures, uow)
      return ReconcileResult(item_id, action, alternate_url_changed)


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
