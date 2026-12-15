from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.persistence.uow import unit_of_work
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.persistence.source.repository import SourceRepository
from .repository import CronRepository


@dataclass(frozen=True)
class CronUnitOfWork(JobUnitOfWork):
  crons: CronRepository


@unit_of_work
def cron_uow(session: AsyncSession) -> CronUnitOfWork:
  return CronUnitOfWork(
    JobRepository(session), SourceRepository(session), CronRepository(session)
  )
