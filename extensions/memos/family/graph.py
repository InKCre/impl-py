import datetime
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import nlargest
from itertools import batched

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY

from app.business.info_base.resolver import Resolver, ResolverManager
from app.persistence.info_base.uow import GraphUnitOfWork
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel
from .schema import CanonicalMemo, MemoCursor, MemoVisibility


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


def attachment_positions(relations: tuple[RelationModel, ...]) -> dict[int, RelationModel]:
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
  return positions


def solve_memo_links(block_id: int, relations: tuple[RelationModel, ...]) -> MemoLinks:
  outgoing = tuple(edge for edge in relations if edge.from_ == block_id)
  positions = attachment_positions(outgoing)
  parents = [edge.to_ for edge in outgoing if edge.content == PARENT_RELATION]
  if len(parents) > 1:
    raise ValueError("Memo has more than one parent relation")
  return MemoLinks(
    attachment_ids=tuple(positions[i].to_ for i in range(len(positions))),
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


class MemoGraph:
  """Persist memo-family roots without product DTO or transport knowledge."""

  @classmethod
  async def create_root(
    cls,
    canonical: CanonicalMemo,
    uow: GraphUnitOfWork,
  ) -> BlockModel:
    return await uow.blocks.create(
      BlockForm(resolver=MEMO_RESOLVER, content=canonical.to_block_content())
    )

  @classmethod
  async def get_root(
    cls,
    block_id: int,
    uow: GraphUnitOfWork,
    *,
    lock: bool = False,
  ) -> BlockModel | None:
    block = await uow.blocks.get(block_id, lock=lock)
    if block is None or block.resolver != MEMO_RESOLVER:
      return None
    return block

  @classmethod
  async def create_comment(
    cls,
    parent_id: int,
    canonical: CanonicalMemo,
    uow: GraphUnitOfWork,
  ) -> BlockModel:
    if await cls.get_root(parent_id, uow) is None:
      raise LookupError(f"Memo memos/{parent_id} not found")
    block = await cls.create_root(canonical, uow)
    if block.id is None:
      raise RuntimeError("Persisted memo comment has no ID")
    await uow.relations.create(block.id, parent_id, PARENT_RELATION)
    return block

  @classmethod
  async def list_comment_roots(
    cls,
    parent_id: int,
    *,
    limit: int,
    after_block_id: int | None,
    uow: GraphUnitOfWork,
  ) -> tuple[tuple[BlockModel, ...], int | None, int]:
    if limit <= 0:
      raise ValueError("comment page limit must be positive")
    if await cls.get_root(parent_id, uow) is None:
      raise LookupError(f"Memo memos/{parent_id} not found")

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

  @classmethod
  async def owned_deletion_plan(
    cls,
    root_id: int,
    uow: GraphUnitOfWork,
  ) -> OwnedDeletionPlan:
    """Traverse only exclusive parent/attachment ownership, never references."""
    if await cls.get_root(root_id, uow, lock=True) is None:
      raise LookupError(f"Memo memos/{root_id} not found")

    visited: set[int] = set()
    comment_ids: list[int] = []
    attachment_ids: list[int] = []

    stack: list[tuple[int, bool]] = [(root_id, False)]
    while stack:
      memo_id, expanded = stack.pop()
      if expanded:
        if memo_id != root_id:
          comment_ids.append(memo_id)
        continue
      if memo_id in visited:
        continue
      visited.add(memo_id)
      relations = await uow.relations.get(memo_id)
      candidates = [
        edge.to_
        for edge in relations
        if edge.from_ == memo_id and edge.content.startswith(ATTACHMENT_RELATION_PREFIX)
      ]
      blocks = await attachment_blocks(uow, set(candidates))
      owners = await attachment_owners(uow, set(blocks))
      for key in candidates:
        if key not in blocks or blocks[key].resolver != ATTACHMENT_RESOLVER:
          continue
        if len(owners[key]) == 1 and owners[key][0].from_ == memo_id:
          attachment_ids.append(key)

      stack.append((memo_id, True))
      for relation in relations:
        if relation.to_ != memo_id or relation.content != PARENT_RELATION:
          continue
        child_id = relation.from_
        parents = await uow.relations.get(
          child_id, include_in=False, include_out=True, content=PARENT_RELATION
        )
        if (
          len(parents) != 1
          or parents[0].to_ != memo_id
          or await cls.get_root(child_id, uow) is None
        ):
          continue
        if child_id not in visited:
          stack.append((child_id, False))

    return OwnedDeletionPlan(
      comment_ids=tuple(comment_ids),
      attachment_ids=tuple(dict.fromkeys(attachment_ids)),
    )


_MINIMUM = datetime.datetime.min.replace(tzinfo=datetime.UTC)


def _memo_projection(
  doc: sa.ColumnElement[dict[str, object]], archived: bool
) -> tuple[sa.ColumnElement[bool], sa.ColumnElement[datetime.datetime | None]]:
  """Only classify canonical data. Everything else goes to the original decoder."""

  def valid_time(field: str) -> sa.ColumnElement[bool]:
    value = doc[field].astext
    return sa.or_(
      sa.func.jsonb_typeof(doc[field]) == "null",
      sa.and_(
        value.regexp_match(r"^\d{4}-\d\d-\d\dT([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d{6})?Z$"),
        sa.func.pg_input_is_valid(value, "timestamptz"),
      ),
    )

  fields = sa.literal(list(CanonicalMemo.model_fields), type_=ARRAY(sa.Text()))
  known = sa.and_(
    sa.case((sa.func.jsonb_typeof(doc) == "object", doc.op("-")(fields) == {})),
    sa.func.jsonb_typeof(doc["body"]) == "string",
    sa.func.jsonb_typeof(doc["archived"]) == "boolean",
    sa.func.jsonb_typeof(doc["pinned"]) == "boolean",
    doc["visibility"].astext.in_(list(MemoVisibility)),
    valid_time("created_at"),
    valid_time("updated_at"),
  )
  created = sa.cast(doc["created_at"].astext, sa.DateTime(timezone=True))
  return (
    doc["archived"].astext == str(archived).lower(),
    sa.case((known, sa.func.coalesce(created, _MINIMUM))),
  )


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
  if hasattr(uow.blocks, "inline_page_candidates"):
    blocks = await uow.blocks.inline_page_candidates(
      MEMO_RESOLVER,
      PARENT_RELATION,
      lambda doc: _memo_projection(doc, archived),
      before=cursor,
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
