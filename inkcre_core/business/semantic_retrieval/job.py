from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.context import current_core
from inkcre_core.persistence.job.uow import job_uow
from inkcre_core.persistence.semantic_retrieval.segments import segment_uow
from inkcre_core.schemas.job import JobModel, JobStatus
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


async def schedule_automatic_semantic_maintenance(
  options: contracts.EmbeddingMaintenanceOptions,
) -> bool:
  """Wake only explicitly segmented profiles. False lets an idle Core sleep."""
  if not current_core().accepting_jobs:
    return False
  async with segment_uow() as repo:
    pending = await repo.pending()
  for profile in pending:
    if not await SemanticRetrievalManager.can_maintain(profile):
      continue
    async with job_uow() as uow:
      if not await uow.jobs.try_admission_lock(SEMANTIC_MAINTAIN_JOB_TYPE):
        return True
      for status in (JobStatus.PENDING, JobStatus.RUNNING):
        jobs, _ = await uow.jobs.list_jobs(
          limit=1, cursor=None, type_=SEMANTIC_MAINTAIN_JOB_TYPE, status=status
        )
        if jobs:
          return True
      parameters = EmbeddingMaintenanceJobParameters(profile=profile, options=options)
      await JobManager.create_in_uow(
        SEMANTIC_MAINTAIN_JOB_TYPE, parameters.model_dump(mode="json"), uow=uow
      )
    await JobManager.notify_worker()
    return True
  return False
