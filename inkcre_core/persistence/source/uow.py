"""Source state, graph and storage participate in one short transaction."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from inkcre_core.context import current_core
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.persistence.info_base.repository import BlockRepository, RelationRepository
from inkcre_core.persistence.info_base.storage import StorageRepository
from inkcre_core.persistence.deployment_config.repository import DeploymentConfigRepository
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.persistence.job.uow import JobUnitOfWork
from .repository import SourceRepository


@dataclass(frozen=True)
class SourceUnitOfWork:
  sources: SourceRepository
  graph: GraphUnitOfWork
  configuration: DeploymentConfigRepository


@asynccontextmanager
async def source_uow() -> AsyncGenerator[SourceUnitOfWork, None]:
  async with current_core().sessions.begin() as session:
    sources = SourceRepository(session)
    yield SourceUnitOfWork(
      sources,
      GraphUnitOfWork(
        BlockRepository(session),
        RelationRepository(session),
        StorageRepository(session),
        JobUnitOfWork(JobRepository(session), sources),
      ),
      DeploymentConfigRepository(session),
    )
