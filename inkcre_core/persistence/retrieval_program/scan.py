from datetime import datetime, timezone
from typing import Literal
import operator

from sqlalchemy import TIMESTAMP, ColumnElement, and_, any_, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import col

from inkcre_core.persistence.info_base.graph import BLOCK_ID, BLOCK_RESOLVER
from inkcre_core.persistence.repository import Repository, in_ids, in_text
from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.schemas.info_base.block import BlockModel

type _Field = Literal["block.resolver", "block.created_at", "relation.content"]
type Condition = (
  tuple[Literal["eq", "ge", "le", "gt", "lt"], _Field, str]
  | tuple[Literal["in"], _Field, tuple[str, ...]]
  | tuple[Literal["and", "or"], Condition, Condition]
)

COMPARISONS = {
  "eq": operator.eq,
  "ge": operator.ge,
  "le": operator.le,
  "gt": operator.gt,
  "lt": operator.lt,
}


def _date(value: str) -> datetime:
  stamp = datetime.fromisoformat(value)
  return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def block_predicate(tree: Condition, depth: int = 0) -> ColumnElement[bool]:
  if depth > 32:
    raise ValueError("Block condition is too deeply nested")
  if tree[0] in ("and", "or"):
    op, left, right = tree
    combine = and_ if op == "and" else or_
    return combine(block_predicate(left, depth + 1), block_predicate(right, depth + 1))
  if tree[1] == "block.resolver":
    if tree[0] == "in":
      return in_text(BLOCK_RESOLVER, tree[2])
    return COMPARISONS[tree[0]](BLOCK_RESOLVER, tree[2])
  if tree[1] == "block.created_at":
    column = col(BlockModel.created_at)
    if tree[0] == "in":
      stamps = [_date(item) for item in tree[2]]
      return column == any_(literal(stamps, type_=ARRAY(TIMESTAMP(timezone=True))))
    return COMPARISONS[tree[0]](column, _date(tree[2]))
  raise ValueError("Expected a Block condition")


class ScanRepository(Repository):
  async def scan(self, tree: Condition, limit: int, offset: int = 0) -> list[BlockModel]:
    query = (
      select(BlockModel)
      .where(block_predicate(tree))
      .order_by(BLOCK_ID)
      .offset(offset)
      .limit(limit)
    )
    return list(await self._session.scalars(query))

  async def matching_ids(self, tree: Condition, ids: list[int]) -> set[int]:
    query = select(BLOCK_ID).where(in_ids(BLOCK_ID, ids), block_predicate(tree))
    return {
      identity for identity in await self._session.scalars(query) if identity is not None
    }


scan_uow = statement_unit_of_work(ScanRepository)
