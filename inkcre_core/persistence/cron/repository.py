import datetime

import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.cron import CronModel


class CronRepository(Repository):
  async def get(
    self, cron_id: int, *, lock: bool = False, skip_locked: bool = False
  ) -> CronModel | None:
    statement = sqlmodel.select(CronModel).where(CronModel.id == cron_id)
    return await self._one_or_none(statement, lock=lock, skip_locked=skip_locked)

  async def database_now(self) -> datetime.datetime:
    return (
      await self._session.execute(sqlmodel.select(sqlmodel.func.statement_timestamp()))
    ).scalar_one()

  async def schedules(self) -> tuple[str, ...]:
    return tuple(
      await self._session.scalars(
        sqlmodel.select(CronModel.schedule).where(sqlmodel.col(CronModel.enabled).is_(True))
      )
    )

  async def enabled_ids(self) -> tuple[int, ...]:
    return tuple(
      await self._session.scalars(
        sqlmodel.select(CronModel.id).where(sqlmodel.col(CronModel.enabled).is_(True))
      )
    )

  async def list(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[CronModel], int | None]:
    return await self._page(CronModel, lambda row: row.id, limit, cursor)

  async def save(self, cron: CronModel) -> None:
    await self._save_and_refresh(cron)

  async def delete(self, cron: CronModel) -> None:
    await self._session.delete(cron)
