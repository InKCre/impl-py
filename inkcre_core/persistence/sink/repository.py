from __future__ import annotations

from collections.abc import Mapping, Sequence
import typing

import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.sink import SinkModel, SinkTypeModel


class SinkRepository(Repository):
  async def sync_types(self, rows: Sequence[Mapping[str, object]]) -> None:
    await self._sync_catalog(SinkTypeModel, rows, "description", "config_schema")

  async def list_types(self):
    return tuple(
      await self._session.scalars(sqlmodel.select(SinkTypeModel).order_by(SinkTypeModel.id))
    )

  async def get_type(self, sink_type: str) -> SinkTypeModel | None:
    return await self._session.get(SinkTypeModel, sink_type)

  async def list(self):
    return tuple(
      await self._session.scalars(
        sqlmodel.select(SinkModel).order_by(sqlmodel.col(SinkModel.id))
      )
    )

  async def page(
    self, limit: int, cursor: int | None
  ) -> tuple[typing.Sequence[SinkModel], int | None]:
    return await self._page(SinkModel, lambda row: row.id, limit, cursor)

  async def get(self, sink_id: int, *, lock: bool = False) -> SinkModel | None:
    statement = sqlmodel.select(SinkModel).where(SinkModel.id == sink_id)
    return await self._one_or_none(statement, lock=lock)

  async def save(self, sink: SinkModel) -> None:
    self._session.add(sink)
    await self._session.flush()

  async def delete(self, sink: SinkModel) -> None:
    await self._session.delete(sink)
