import sqlalchemy
from sqlalchemy.dialects.postgresql import JSONB

from inkcre_core.persistence.info_base.graph import BLOCK_RESOLVER, BLOCK_STORAGE
from inkcre_core.schemas.info_base.query import BlockQueryFilters


def block_predicates(filters: BlockQueryFilters | None) -> list:
  conditions = []
  if filters is not None:
    if filters.resolver is not None:
      conditions.append(BLOCK_RESOLVER == filters.resolver.eq)
    if filters.storage is not None:
      conditions.append(BLOCK_STORAGE == filters.storage.eq)
  return conditions


def safe_jsonb(
  value: sqlalchemy.SQLColumnExpression[str | None] | str,
) -> sqlalchemy.ColumnElement[dict[str, object] | None]:
  """Ignore non-JSON content when scanning mixed resolvers or relation types."""
  return sqlalchemy.case(
    (sqlalchemy.func.pg_input_is_valid(value, "jsonb"), sqlalchemy.cast(value, JSONB))
  )
