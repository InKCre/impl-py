"""Graph transaction composition; repositories share one private session."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from inkcre_core.context import current_core
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.persistence.source.repository import SourceRepository

from .repository import BlockRepository, RelationRepository
from .storage import StorageRepository


@dataclass(frozen=True)
class GraphUnitOfWork:
  blocks: BlockRepository
  relations: RelationRepository
  storage: StorageRepository
  job_admission: JobUnitOfWork | None = None


@asynccontextmanager
async def graph_uow(
  *, repeatable_read: bool = False, admit_jobs: bool = False
) -> AsyncGenerator[GraphUnitOfWork, None]:
  """Commit on success; roll back on failure and always close the session."""
  async with current_core().sessions.begin() as session:
    if repeatable_read:
      await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    yield GraphUnitOfWork(
      BlockRepository(session),
      RelationRepository(session),
      StorageRepository(session),
      JobUnitOfWork(JobRepository(session), SourceRepository(session))
      if admit_jobs
      else None,
    )
