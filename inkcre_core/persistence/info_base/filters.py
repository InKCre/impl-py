import sqlalchemy
from sqlalchemy.dialects.postgresql import JSONB
import sqlmodel

from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters


def block_predicates(filters: BlockQueryFilters | None) -> list:
  conditions = []
  if filters is not None:
    if filters.resolver is not None:
      conditions.append(sqlmodel.col(BlockModel.resolver) == filters.resolver.eq)
    if filters.storage is not None:
      conditions.append(sqlmodel.col(BlockModel.storage) == filters.storage.eq)
  return conditions


def safe_jsonb(value) -> sqlalchemy.ColumnElement[dict[str, object] | None]:
  return sqlalchemy.case(
    (sqlalchemy.func.pg_input_is_valid(value, "jsonb"), sqlalchemy.cast(value, JSONB))
  )
