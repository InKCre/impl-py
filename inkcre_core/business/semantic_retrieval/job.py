from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.job import JobHandler
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.semantic_retrieval import EmbeddingMaintenanceJobParameters

from .main import SemanticRetrievalManager


SEMANTIC_MAINTAIN_JOB_TYPE = contracts.SEMANTIC_MAINTAIN.id
SEMANTIC_REBUILD_JOB_TYPE = contracts.SEMANTIC_REBUILD.id


async def _can_maintain(parameters: EmbeddingMaintenanceJobParameters) -> bool:
  return await SemanticRetrievalManager.can_maintain(parameters.profile)


class SemanticMaintainJobHandler(JobHandler[EmbeddingMaintenanceJobParameters]):
  definition = contracts.SEMANTIC_MAINTAIN
  can_handle = staticmethod(_can_maintain)

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: EmbeddingMaintenanceJobParameters
  ) -> None:
    report = await SemanticRetrievalManager.maintain(parameters.profile, parameters.options)
    job.state = report.model_dump(mode="json")


class SemanticRebuildJobHandler(JobHandler[EmbeddingMaintenanceJobParameters]):
  definition = contracts.SEMANTIC_REBUILD
  can_handle = staticmethod(_can_maintain)

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: EmbeddingMaintenanceJobParameters
  ) -> None:
    report = await SemanticRetrievalManager.rebuild(parameters.profile, parameters.options)
    job.state = report.model_dump(mode="json")
