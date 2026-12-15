import datetime
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import nlargest
from itertools import batched

import sqlalchemy as sa
import sqlmodel

from app.business.info_base.resolver import Resolver, ResolverManager
from app.persistence.info_base.uow import GraphUnitOfWork
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel
from .schema import CanonicalMemo, MemoCursor


MEMO_RESOLVER = "extensions.memos.memo.v1"
ATTACHMENT_RESOLVER = "extensions.memos.attachment.v2"
ATTACHMENT_RELATION_PREFIX = "attachment:"
CONTENT_RELATION = "content"
PARENT_RELATION = "parent"
REFERENCE_RELATION = "reference"


@dataclass(frozen=True)
class MemoLinks:
  attachment_ids: tuple[int, ...]
  parent_id: int | None
  reference_ids: tuple[int, ...]


@dataclass(frozen=True)
class OwnedDeletionPlan:
  """Exclusively-owned descendants eligible for best-effort cleanup."""

  comment_ids: tuple[int, ...]
  attachment_ids: tuple[int, ...]


def attachment_positions(relations: tuple[RelationModel, ...]) -> tuple[RelationModel, ...]:
  positions: dict[int, RelationModel] = {}
  for edge in relations:
    if not edge.content.startswith(ATTACHMENT_RELATION_PREFIX):
      continue
    raw = edge.content.removeprefix(ATTACHMENT_RELATION_PREFIX)
    if not raw.isdigit():
      raise ValueError(f"Invalid attachment relation: {edge.content}")
    position = int(raw)
    if position in positions:
      raise ValueError(f"Duplicate attachment position: {position}")
    positions[position] = edge
  if sorted(positions) != list(range(len(positions))):
    raise ValueError("Attachment positions must be contiguous and zero-based")
  return tuple(positions[i] for i in range(len(positions)))


def solve_memo_links(block_id: int, relations: tuple[RelationModel, ...]) -> MemoLinks:
  outgoing = tuple(edge for edge in relations if edge.from_ == block_id)
  positions = attachment_positions(outgoing)
  parents = [edge.to_ for edge in outgoing if edge.content == PARENT_RELATION]
  if len(parents) > 1:
    raise ValueError("Memo has more than one parent relation")
  return MemoLinks(
    attachment_ids=tuple(edge.to_ for edge in positions),
    parent_id=parents[0] if parents else None,
    reference_ids=tuple(
      edge.to_ for edge in outgoing if edge.content == REFERENCE_RELATION
    ),
  )


async def attachment_blocks(
  uow: GraphUnitOfWork, ids: set[int], *, lock: bool = False
) -> dict[int, BlockModel]:
  # Lock in identity order across batches, independently of display order.
  return {
    block.id: block
    for page in batched(sorted(ids), 1000)
    for block in await uow.blocks.get_many(page, lock=lock)
    if block.id is not None
  }


async def attachment_owners(
  uow: GraphUnitOfWork, ids: set[int]
) -> defaultdict[int, list[RelationModel]]:
  """Include owners outside the selected page to detect conflicting claims."""
  owners: defaultdict[int, list[RelationModel]] = defaultdict(list)
  for page in batched(ids, 1000):
    cursor = None
    while True:
      rows = await uow.relations.get_endpoint_page(
        page, endpoint="to", cursor=cursor, limit=1000
      )
      for edge in rows:
        if edge.content.startswith(ATTACHMENT_RELATION_PREFIX):
          owners[edge.to_].append(edge)
      if len(rows) < 1000:
        break
      cursor = rows[-1].id
  return owners


class MemoRead:
  """Rows for one read, shared only by the resolvers created for that page."""

  def __init__(self) -> None:
    self.links: dict[int, MemoLinks] = {}
    self.blocks: dict[int, BlockModel] = {}
    self.relations: defaultdict[int, list[RelationModel]] = defaultdict(list)

  def resolver(self, block: BlockModel) -> Resolver:
    resolver = ResolverManager.get(block)
    # These imports register classes. Look up the live decoder before loading them.
    from .attachment_resolver import AttachmentResolver
    from .resolver import MemoResolver

    if isinstance(resolver, AttachmentResolver) or (
      isinstance(resolver, MemoResolver) and block.id in self.links
    ):
      resolver._page = self
    return resolver

  @classmethod
  async def memos(cls, uow: GraphUnitOfWork, roots: tuple[BlockModel, ...]) -> "MemoRead":
    rows = cls()
    ids = tuple(block.id for block in roots if block.id is not None)
    outgoing: defaultdict[int, list[RelationModel]] = defaultdict(list)
    for edge in await uow.relations.get_outgoing_many(ids):
      outgoing[edge.from_].append(edge)
    rows.links = {key: solve_memo_links(key, tuple(outgoing[key])) for key in ids}
    await rows.load_attachments(
      uow, {key for links in rows.links.values() for key in links.attachment_ids}
    )
    return rows

  async def load_attachments(self, uow: GraphUnitOfWork, ids: set[int]) -> None:
    self.blocks = await attachment_blocks(uow, ids)
    await self.load_edges(uow, ids)

  async def load_edges(self, uow: GraphUnitOfWork, ids: set[int]) -> None:
    self.relations = await attachment_owners(uow, ids)
    for page in batched(ids, 1000):
      for edge, target in await uow.relations.get_outgoing_blocks(page, CONTENT_RELATION):
        self.relations[edge.from_].append(edge)
        self.blocks[edge.to_] = target


class MemoNotFoundError(LookupError):
  pass


async def create_root(canonical: CanonicalMemo, uow: GraphUnitOfWork) -> BlockModel:
  return await uow.blocks.create(
    BlockForm(resolver=MEMO_RESOLVER, content=canonical.to_block_content())
  )


async def find_root(
  block_id: int, uow: GraphUnitOfWork, *, lock: bool = False
) -> BlockModel | None:
  block = await uow.blocks.get(block_id, lock=lock)
  if block is None or block.resolver != MEMO_RESOLVER:
    return None
  return block


async def require_root(
  block_id: int, uow: GraphUnitOfWork, *, lock: bool = False
) -> BlockModel:
  block = await find_root(block_id, uow, lock=lock)
  if block is None:
    raise MemoNotFoundError(f"Memo memos/{block_id} not found")
  return block


async def list_comment_roots(
  parent_id: int, uow: GraphUnitOfWork, *, limit: int, after_block_id: int | None
) -> tuple[tuple[BlockModel, ...], int | None, int]:
  if limit <= 0:
    raise ValueError("comment page limit must be positive")
  await require_root(parent_id, uow)

  if hasattr(uow.blocks, "incoming_source_page"):
    roots, total = await uow.blocks.incoming_source_page(
      parent_id, PARENT_RELATION, MEMO_RESOLVER, before=after_block_id, limit=limit + 1
    )
  else:  # Host 0.3.12 has no source pagination.
    edges = await uow.relations.get(parent_id, include_out=False, content=PARENT_RELATION)
    sources = await uow.blocks.get_many({edge.from_ for edge in edges})
    by_id = {b.id: b for b in sources if b.id is not None and b.resolver == MEMO_RESOLVER}
    total = len(by_id)
    roots = tuple(
      by_id[key]
      for key in sorted(by_id, reverse=True)
      if after_block_id is None or key < after_block_id
    )
  selected = roots[:limit]
  return selected, selected[-1].id if len(roots) > limit else None, total


async def owned_deletion_plan(root_id: int, uow: GraphUnitOfWork) -> OwnedDeletionPlan:
  """Traverse only exclusive parent/attachment ownership, never references."""
  await require_root(root_id, uow, lock=True)

  root_links = await uow.relations.get(root_id)
  links = root_links
  level = {root_id}
  # Insertion order records breadth first, so reversing it visits descendants first.
  tree = {root_id: None}
  while level:
    children = {
      edge.from_ for edge in links if edge.content == PARENT_RELATION and edge.to_ in level
    } - tree.keys()
    # Either endpoint can return a row. Keep distinct rows, even for the same parent.
    edges = {
      edge.id: edge
      for page in batched(children, 1000)
      for edge in await uow.relations.get_for_endpoints(page, contents=(PARENT_RELATION,))
    }
    links = tuple(edges.values())
    parents: defaultdict[int, list[int]] = defaultdict(list)
    for edge in links:
      parents[edge.from_].append(edge.to_)
    level = {
      block.id
      for page in batched(children, 1000)
      for block in await uow.blocks.get_many(page)
      if block.id is not None
      and block.resolver == MEMO_RESOLVER
      and len(parents[block.id]) == 1
      and parents[block.id][0] in level
    }
    tree.update(dict.fromkeys(level))

  comments = tuple(tree)[1:]
  candidates = {
    edge.to_
    for edge in root_links
    if edge.from_ == root_id and edge.content.startswith(ATTACHMENT_RELATION_PREFIX)
  } | {
    edge.to_
    for page in batched(comments, 1000)
    for edge in await uow.relations.get_outgoing_many(
      page, content_prefix=ATTACHMENT_RELATION_PREFIX
    )
  }
  blocks = await attachment_blocks(uow, candidates)
  owners = await attachment_owners(uow, set(blocks))
  return OwnedDeletionPlan(
    comment_ids=comments[::-1],
    attachment_ids=tuple(
      key
      for key, block in blocks.items()
      if block.resolver == ATTACHMENT_RESOLVER
      and len(owners[key]) == 1
      and owners[key][0].from_ in tree
    ),
  )


_MINIMUM = datetime.datetime.min.replace(tzinfo=datetime.UTC)


async def select_top_level_roots(
  uow: GraphUnitOfWork,
  *,
  archived: bool,
  after: MemoCursor | None,
  limit: int,
) -> tuple[tuple[BlockModel, ...], MemoCursor | None]:
  """Apply family state/top-level/keyset semantics to resolver roots."""
  if limit <= 0:
    raise ValueError("memo page limit must be positive")

  cursor = (after.created_at or _MINIMUM, after.block_id) if after else None
  if hasattr(uow.blocks, "indexed_page_candidates"):
    # memo_v1_key stores the archive bit followed by a fixed-width UTC timestamp.
    prefix = f"{int(archived)}/"
    before = (f"{int(archived) + 1}/", 0)
    if cursor:
      instant, key = cursor
      stamp = instant.replace(tzinfo=None).isoformat(timespec="microseconds")
      before = prefix + stamp, key
    blocks = await uow.blocks.indexed_page_candidates(
      MEMO_RESOLVER,
      PARENT_RELATION,
      sa.func.inkcre_internal.memo_v1_key(
        sqlmodel.col(BlockModel.content).collate("C"), type_=sa.Text()
      ),
      bounds=(prefix, before),
      limit=limit + 1,
    )
  else:  # Host 0.3.12
    blocks = await uow.blocks.without_outgoing_relation(
      (MEMO_RESOLVER,), PARENT_RELATION, limit=None
    )

  def candidates() -> Iterator[tuple[datetime.datetime, int, BlockModel]]:
    for block in blocks:
      if block.id is None:
        continue
      memo = CanonicalMemo.from_block_content(block.content)
      key = (memo.created_at or _MINIMUM, block.id)
      if memo.archived == archived and (cursor is None or key < cursor):
        yield *key, block

  selected = nlargest(limit + 1, candidates())
  next_cursor = None
  if len(selected) > limit:
    selected.pop()
    _, key, last = selected[-1]
    created = CanonicalMemo.from_block_content(last.content).created_at
    next_cursor = MemoCursor(created_at=created, block_id=key)
  return tuple(block for _, _, block in selected), next_cursor
