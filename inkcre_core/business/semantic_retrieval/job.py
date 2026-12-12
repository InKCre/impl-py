from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.job import JobHandler
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.semantic_retrieval import EmbeddingMaintenanceJobParameters

from .main import SemanticRetrievalManager


SEMANTIC_MAINTAIN_JOB_TYPE = contracts.SEMANTIC_MAINTAIN.id
SEMANTIC_REBUILD_JOB_TYPE = contracts.SEMANTIC_REBUILD.id


class SemanticMaintainJobHandler(
  JobHandler[EmbeddingMaintenanceJobParameters], job_type=contracts.SEMANTIC_MAINTAIN
):
  @classmethod
  async def can_handle(cls, parameters: EmbeddingMaintenanceJobParameters) -> bool:
    return await SemanticRetrievalManager.can_maintain(parameters.profile)

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: EmbeddingMaintenanceJobParameters
  ) -> None:
    report = await SemanticRetrievalManager.maintain(parameters.profile, parameters.options)
    job.state = report.model_dump(mode="json")


class SemanticRebuildJobHandler(
  JobHandler[EmbeddingMaintenanceJobParameters], job_type=contracts.SEMANTIC_REBUILD
):
  @classmethod
  async def can_handle(cls, parameters: EmbeddingMaintenanceJobParameters) -> bool:
    return await SemanticRetrievalManager.can_maintain(parameters.profile)

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: EmbeddingMaintenanceJobParameters
  ) -> None:
    report = await SemanticRetrievalManager.rebuild(parameters.profile, parameters.options)
    job.state = report.model_dump(mode="json")
