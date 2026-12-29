from sqlalchemy import SQLColumnExpression, Select
from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.persistence.repository import seek_page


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
