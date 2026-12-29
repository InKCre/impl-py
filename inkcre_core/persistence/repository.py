from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
import datetime

import sqlalchemy as sa
from sqlalchemy import Select, or_
from sqlalchemy.dialects.postgresql import ARRAY, Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession
import sqlmodel

from inkcre_core.utils.pagination import keyset_page


def any_id(ids: Collection[int]) -> sa.ColumnElement[bool]:
  return sa.any_(sa.literal(list(ids), type_=ARRAY(sa.Integer())))


def in_ids(
  column: sa.SQLColumnExpression[int | None], ids: Collection[int]
) -> sa.ColumnElement[bool]:
  """Keep small IN lists visible to the planner. Bind large sets as one array."""
  if len(ids) <= 32:
    return column.in_(ids)
  return column == any_id(ids)


def text_array(values: Iterable[str]) -> sa.BindParameter[Sequence[str]]:
  return sa.literal(list(values), type_=ARRAY(sa.Text()))


def in_text(
  column: sa.SQLColumnExpression[str],
  values: Collection[str] | sa.BindParameter[Sequence[str]],
) -> sa.ColumnElement[bool]:
  if not isinstance(values, sa.BindParameter):
    if len(values) <= 32:
      return column.in_(values)
    values = text_array(values)
  # IS TRUE keeps this a hashable filter even when a prepared plan cannot see the values.
  return column.in_(sa.select(sa.func.unnest(values))).is_(True)


def seek_page[Row: tuple, Key](
  statement: Select[Row],
  key: sa.SQLColumnExpression[Key | None],
  cursor: Key | None,
  limit: int | None,
) -> Select[Row]:
  """Seek by an ascending unique key, fetching one extra row for the next cursor."""
  statement = statement.order_by(key)
  if cursor is not None:
    statement = statement.where(key > cursor)
  return statement.limit(limit + 1) if limit is not None else statement


def locked_rows[T: tuple](statement: Select[T], *, skip_locked: bool = False) -> Select[T]:
  """Refresh earlier reads from the rows actually locked, after the session's autoflush."""
  return statement.with_for_update(skip_locked=skip_locked).execution_options(
    populate_existing=True
  )


def publish_by_id(statement: Insert, *columns: str) -> Insert:
  """Only rewrite rows whose publisher-owned fields changed."""
  updates = {name: statement.excluded[name] for name in columns}
  table = statement.table.c
  return statement.on_conflict_do_update(
    index_elements=["id"],
    set_=updates,
    where=or_(*(table[key].is_distinct_from(value) for key, value in updates.items())),
  )


class Repository:
  """Queries share the session owned by the calling unit of work."""

  def __init__(self, session: AsyncSession) -> None:
    self._session = session

  async def database_now(self) -> datetime.datetime:
    """Transaction time. Cron uses the statement clock instead."""
    return (
      await self._session.execute(sqlmodel.select(sqlmodel.func.current_timestamp()))
    ).scalar_one()

  async def _scan[T](self, statement: Select[tuple[T]], visit: Callable[[T], None]) -> None:
    """Keep a single snapshot and release the cursor even if validation fails."""
    rows = await self._session.stream_scalars(statement.execution_options(yield_per=256))
    try:
      async for batch in rows.partitions():
        for row in batch:
          visit(row)
    finally:
      await rows.close()

  async def _one_or_none[T](
    self, statement: Select[tuple[T]], *, lock: bool, skip_locked: bool = False
  ) -> T | None:
    if lock:
      statement = locked_rows(statement, skip_locked=skip_locked)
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
  ) -> tuple[list[Row], Key | None]:
    statement = seek_page(sqlmodel.select(model), sqlmodel.col(key(model)), cursor, limit)
    rows = list(await self._session.scalars(statement))
    return keyset_page(rows, limit, key)

  async def _sync_catalog(
    self,
    model: type[sqlmodel.SQLModel],
    rows: Sequence[Mapping[str, object]],
    *columns: str,
  ) -> None:
    """Publish definitions by id, updating only the fields owned by the publisher."""
    if not rows:
      return
    await self._session.execute(publish_by_id(insert(model).values(rows), *columns))
