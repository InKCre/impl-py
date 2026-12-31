from collections.abc import AsyncGenerator, Collection
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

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
  async with transaction(repeatable_read=repeatable_read) as session:
    yield GraphUnitOfWork.from_session(
      session,
      JobUnitOfWork(JobRepository(session), SourceRepository(session))
      if admit_jobs
      else None,
    )


def entity_read_uow(
  blocks: Collection[int], relations: Collection[int]
) -> AbstractAsyncContextManager[GraphUnitOfWork]:
  """A mixed selection spans two statements which must see the same snapshot."""
  return graph_uow(repeatable_read=True) if blocks and relations else graph_read_uow()
