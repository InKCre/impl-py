from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from inkcre_core.persistence.deployment_config.repository import DeploymentConfigRepository
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.persistence.source.repository import SourceRepository

from inkcre_core.persistence.uow import statement_unit_of_work, transaction

from .repository import BlockRepository, RelationRepository
from .storage import StorageRepository


@dataclass(frozen=True)
class GraphUnitOfWork:
  blocks: BlockRepository
  relations: RelationRepository
  storage: StorageRepository
  configuration: DeploymentConfigRepository
  job_admission: JobUnitOfWork | None = None

  @classmethod
  def from_session(
    cls, session: AsyncSession, job_admission: JobUnitOfWork | None
  ) -> "GraphUnitOfWork":
    async def write_publication(statement: Executable) -> bool:
      # A concurrent capture or prune can conflict with this repeatable-read
      # snapshot. Roll back only the archival statement in that case.
      try:
        async with session.begin_nested():
          await session.execute(statement)
      except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != "40001":
          raise
        return False
      return True

    return cls(
      BlockRepository(session),
      RelationRepository(session, write_publication),
      StorageRepository(session),
      DeploymentConfigRepository(session),
      job_admission,
    )


graph_read_uow = statement_unit_of_work(
  lambda session: GraphUnitOfWork.from_session(session, None)
)


@asynccontextmanager
async def graph_uow(
  *, repeatable_read: bool = False, admit_jobs: bool = False
) -> AsyncGenerator[GraphUnitOfWork, None]:
  """Commit on success; roll back on failure and always close the session."""
  async with transaction() as session:
    if repeatable_read:
      await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    yield GraphUnitOfWork.from_session(
      session,
      JobUnitOfWork(JobRepository(session), SourceRepository(session))
      if admit_jobs
      else None,
    )
