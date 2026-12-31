import pydantic
import sqlmodel
from sqlalchemy import select, SQLColumnExpression, Select
from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.persistence.repository import Repository, seek_page
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.utils.pagination import keyset_page


async def metadata_page[Key: (str, int)](
  session: AsyncSession,
  statement: Select,
  key: SQLColumnExpression[Key | None],
  *,
  limit: int,
  after: Key | None,
) -> list[dict[str, object]]:
  """Seek by the unique key and retain one lookahead row, never full records."""
  if not 1 <= limit <= 100:
    raise ValueError("Discovery limit must be between 1 and 100")
  rows = await session.execute(seek_page(statement, key, after, limit))
  return [dict(row) for row in rows.mappings()]


class Directory(Repository):
  async def entries[Item: pydantic.BaseModel, Key: (str, int)](
    self,
    table: type[sqlmodel.SQLModel],
    item: type[Item],
    key: str,
    *,
    limit: int | None,
    cursor: Key | None,
  ) -> tuple[list[Item], Key | None]:
    """Select only the public columns declared by the response model."""
    query = select(*(getattr(table, name) for name in item.model_fields))
    column = getattr(table, key)
    if table is ExtensionModel:
      # Preserve the original Python name ordering across database locales.
      column = column.collate("C")
    rows = await self._session.execute(seek_page(query, column, cursor, limit))
    return keyset_page(
      [item.model_validate(row) for row in rows.mappings()],
      limit,
      lambda row: getattr(row, key),
    )
