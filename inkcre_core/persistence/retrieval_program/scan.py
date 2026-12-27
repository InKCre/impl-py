from datetime import datetime, timezone
from typing import Any
import operator

from sqlalchemy import ColumnElement, and_, or_, select
from sqlmodel import col

from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.schemas.info_base.block import BlockModel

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


def block_predicate(tree: tuple, depth: int = 0) -> ColumnElement[bool]:
  if depth > 32:
    raise ValueError("Block condition is too deeply nested")
  op, field, value = tree
  if op in ("and", "or"):
    combine = and_ if op == "and" else or_
    return combine(block_predicate(field, depth + 1), block_predicate(value, depth + 1))
  column: Any
  match field:
    case "block.resolver":
      column, convert = col(BlockModel.resolver), str
    case "block.created_at":
      column, convert = col(BlockModel.created_at), _date
    case _:
      raise ValueError("Expected a Block condition")
  if op == "in":
    return column.in_([convert(item) for item in value])
  return COMPARISONS[op](column, convert(value))


class ScanRepository(Repository):
  async def scan(self, tree: tuple, limit: int, offset: int = 0) -> list[BlockModel]:
    query = (
      select(BlockModel)
      .where(block_predicate(tree))
      .order_by(col(BlockModel.id))
      .offset(offset)
      .limit(limit)
    )
    return list(await self._session.scalars(query))

  async def matching_ids(self, tree: tuple, ids: list[int]) -> set[int]:
    key = col(BlockModel.id)
    query = select(key).where(key.in_(ids), block_predicate(tree))
    return {
      identity for identity in await self._session.scalars(query) if identity is not None
    }


scan_uow = statement_unit_of_work(ScanRepository)
