from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.context import current_core
from inkcre_core.persistence.job.uow import job_uow
from inkcre_core.persistence.semantic_retrieval.media import media_uow
from inkcre_core.schemas.job import JobModel, JobStatus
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


async def schedule_automatic_semantic_maintenance(
  options: contracts.EmbeddingMaintenanceOptions,
) -> bool:
  """Wake explicitly segmented and media profiles. False lets an idle Core sleep."""
  if not current_core().accepting_jobs:
    return False
  from inkcre_core.business.media_retrieval.maintenance import kinds

  async with media_uow() as repo:
    await repo.discover(kinds())
    pending = await repo.pending(
      paused_media_storages=current_core().options.paused_index_storage_ids
    )
  # One maintenance slot is shared by media and text. Continue after the last
  # admitted profile so a large import cannot monopolize it across restarts.
  if len(pending) > 1:
    async with job_uow() as uow:
      recent, _ = await uow.jobs.list_jobs(
        limit=1, cursor=None, type_=SEMANTIC_MAINTAIN_JOB_TYPE, status=None
      )
    if recent and (last := recent[0].parameters.get("profile")) is not None:
      pending.sort(key=lambda profile: (profile <= last, profile))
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
