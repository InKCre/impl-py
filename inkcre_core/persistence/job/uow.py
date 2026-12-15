from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.persistence.uow import unit_of_work
from inkcre_core.persistence.source.repository import SourceRepository
from .repository import JobRepository


@dataclass(frozen=True)
class JobUnitOfWork:
  jobs: JobRepository
  sources: SourceRepository


@unit_of_work
def job_uow(session: AsyncSession) -> JobUnitOfWork:
  return JobUnitOfWork(JobRepository(session), SourceRepository(session))
