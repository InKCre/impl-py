from sqlalchemy import Index, MetaData, text

from inkcre_core.database_contract import CORE_SCHEMA, PROTOCOL_SCHEMA
from inkcre_core.schemas import Base
from inkcre_core.libs.obsrv.log_record import LogModel


_qualified_log_table = f"{PROTOCOL_SCHEMA}.{LogModel.__tablename__}"
if _qualified_log_table not in Base.metadata.tables:
  LogModel.__table__.to_metadata(Base.metadata)  # type: ignore[attr-defined]


# This migration-owned index uses a function outside the protocol schema.
_blocks = Base.metadata.tables[f"{PROTOCOL_SCHEMA}.blocks"]
Index(
  "blocks_memo_v1_key_idx",
  text('inkcre_internal.memo_v1_key(content COLLATE "C")'),
  _blocks.c.id,
  postgresql_where=_blocks.c.resolver == "extensions.memos.memo.v1",
)


def get_target_metadata() -> MetaData:
  """Return all application tables expected to participate in migrations."""
  if _qualified_log_table not in Base.metadata.tables:
    raise RuntimeError(
      f"Migration metadata is missing required table: {LogModel.__tablename__}"
    )
  return Base.metadata


def include_protocol_object(
  object_,
  name: str | None,
  type_: str,
  reflected: bool,
  compare_to,
) -> bool:
  """Restrict Alembic comparison to the application schemas."""
  if not reflected:
    return True
  if type_ == "table":
    return object_.schema in {PROTOCOL_SCHEMA, CORE_SCHEMA}
  table = getattr(object_, "table", None)
  if table is not None:
    return table.schema in {PROTOCOL_SCHEMA, CORE_SCHEMA}
  return True
