from collections.abc import Callable, Mapping, Sequence
import datetime

from sqlalchemy import ColumnElement, Select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
import sqlmodel


class Repository:
  """Queries share the session owned by the calling unit of work."""

  def __init__(self, session: AsyncSession) -> None:
    self._session = session

  async def database_now(self) -> datetime.datetime:
    """Transaction time. Cron uses the statement clock instead."""
    return (
      await self._session.execute(sqlmodel.select(sqlmodel.func.current_timestamp()))
    ).scalar_one()

  async def _one_or_none[T](
    self, statement: Select[tuple[T]], *, lock: bool, skip_locked: bool = False
  ) -> T | None:
    if lock:
      statement = statement.with_for_update(skip_locked=skip_locked)
    return (await self._session.scalars(statement)).one_or_none()

  async def _save_and_refresh(self, row: sqlmodel.SQLModel) -> None:
    self._session.add(row)
    await self._session.flush()
    await self._session.refresh(row)

  async def _page[Row: sqlmodel.SQLModel, Key: (int, str)](
    self,
    model: type[Row],
    key: Callable[[type[Row] | Row], Key | None],
    limit: int | None,
    cursor: Key | None,
    *,
    where: tuple[ColumnElement[bool], ...] = (),
  ) -> tuple[list[Row], Key | None]:
    """Seek by one unique key. The extra row signals that another page exists."""
    column = sqlmodel.col(key(model))
    statement = sqlmodel.select(model).where(*where).order_by(column)
    if cursor is not None:
      statement = statement.where(column > cursor)
    if limit is not None:
      statement = statement.limit(limit + 1)
    rows = list(await self._session.scalars(statement))
    if limit is None or len(rows) <= limit:
      return rows, None
    return rows[:limit], key(rows[limit - 1])

  async def _sync_catalog(
    self,
    model: type[sqlmodel.SQLModel],
    rows: Sequence[Mapping[str, object]],
    *columns: str,
  ) -> None:
    """Publish definitions by id, updating only the fields owned by the publisher."""
    if not rows:
      return
    statement = insert(model).values(rows)
    await self._session.execute(
      statement.on_conflict_do_update(
        index_elements=["id"],
        set_={name: statement.excluded[name] for name in columns},
      )
    )
