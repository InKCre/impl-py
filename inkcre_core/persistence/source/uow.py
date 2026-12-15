from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.persistence.uow import unit_of_work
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


@unit_of_work
def source_uow(session: AsyncSession) -> SourceUnitOfWork:
  sources = SourceRepository(session)
  return SourceUnitOfWork(
    sources,
    GraphUnitOfWork(
      BlockRepository(session),
      RelationRepository(session),
      StorageRepository(session),
      JobUnitOfWork(JobRepository(session), sources),
    ),
    DeploymentConfigRepository(session),
  )
