import datetime
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import nlargest

import sqlalchemy as sa
import sqlmodel

from app.persistence.info_base.uow import GraphUnitOfWork
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel
from .schema import CanonicalMemo, MemoCursor


MEMO_RESOLVER = "extensions.memos.memo.v1"
ATTACHMENT_RESOLVER = "extensions.memos.attachment.v2"
ATTACHMENT_FILE_ORIGIN = "inkcre/memos"
ATTACHMENT_RELATION_PREFIX = "attachment:"
CONTENT_RELATION = "content"
PARENT_RELATION = "parent"
REFERENCE_RELATION = "reference"


@dataclass(frozen=True)
class MemoLinks:
  attachment_ids: tuple[int, ...]
  parent_id: int | None
  reference_ids: tuple[int, ...]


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
  outgoing = tuple(edge for edge in relations if edge.from_block_id == block_id)
  positions = attachment_positions(outgoing)
  parents = [edge.to_block_id for edge in outgoing if edge.content == PARENT_RELATION]
  if len(parents) > 1:
    raise ValueError("Memo has more than one parent relation")
  return MemoLinks(
    attachment_ids=tuple(edge.to_block_id for edge in positions),
    parent_id=parents[0] if parents else None,
    reference_ids=tuple(
      edge.to_block_id for edge in outgoing if edge.content == REFERENCE_RELATION
    ),
  )


def is_attachment(block: BlockModel) -> bool:
  metadata = block.file_metadata
  if metadata is not None:
    return metadata.origin == ATTACHMENT_FILE_ORIGIN
  return block.resolver == ATTACHMENT_RESOLVER


async def attachment_owners(
  uow: GraphUnitOfWork, ids: set[int]
) -> defaultdict[int, list[RelationModel]]:
  """Include owners outside the selected page to detect conflicting claims."""
  owners: defaultdict[int, list[RelationModel]] = defaultdict(list)

  def collect(edge: RelationModel) -> None:
    if edge.content.startswith(ATTACHMENT_RELATION_PREFIX):
      owners[edge.to_block_id].append(edge)

  await uow.relations.scan_for_endpoints(ids, endpoint="to", visit=collect)
  return owners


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

  roots, total = await uow.blocks.incoming_source_page(
    parent_id, PARENT_RELATION, MEMO_RESOLVER, before=after_block_id, limit=limit + 1
  )
  selected = roots[:limit]
  return selected, selected[-1].id if len(roots) > limit else None, total


async def delete_tree(root_id: int, uow: GraphUnitOfWork) -> tuple[int, ...]:
  """Delete the memo and its owned comments. Check files again after commit."""
  if await uow.blocks.lock_resolver(root_id) != MEMO_RESOLVER:
    raise MemoNotFoundError(f"Memo memos/{root_id} not found")
  tree, candidates = await uow.relations.exclusive_tree(
    root_id, MEMO_RESOLVER, PARENT_RELATION, ATTACHMENT_RELATION_PREFIX
  )
  await uow.blocks.delete_many(tree)
  return tuple(sorted(candidates))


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
