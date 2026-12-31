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


async def _can_maintain(parameters: EmbeddingMaintenanceJobParameters) -> bool:
  return await SemanticRetrievalManager.can_maintain(parameters.profile)


class SemanticMaintainJobHandler(JobHandler[contracts.SemanticMaintainParameters]):
  definition = contracts.SEMANTIC_MAINTAIN

  @staticmethod
  def _automatic(parameters: contracts.SemanticMaintainParameters) -> bool:
    # JobManager persists the explicit default on submission. Earlier jobs
    # with a fixed profile could be automatic. Never expand their scope.
    return parameters.automatic or (
      parameters.profile is not None and "automatic" not in parameters.model_fields_set
    )

  @classmethod
  async def can_handle(cls, parameters: contracts.SemanticMaintainParameters) -> bool:
    if await _can_maintain(parameters):
      return True
    if not cls._automatic(parameters):
      return False
    # An obsolete request can be closed here even without model credentials.
    async with media_uow() as repo:
      return parameters.profile not in await repo.pending()

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: contracts.SemanticMaintainParameters
  ) -> None:
    automatic = cls._automatic(parameters)
    if automatic:
      async with media_uow() as repo:
        if parameters.profile not in await repo.pending():
          job.state = {"profile": parameters.profile, "skipped": "no_longer_due"}
          return
    report = await SemanticRetrievalManager.maintain(
      parameters.profile, parameters.options, automatic=automatic
    )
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
  """Wake explicitly segmented and media profiles. False lets an idle Core sleep."""
  if not current_core().accepting_jobs:
    return False
  from inkcre_core.business.media_retrieval.maintenance import kinds

  async with media_uow() as repo:
    readers = kinds()
    await repo.discover(readers)
    pending = await repo.pending(media_resolvers=list(readers))
  eligible = [p for p in pending if await SemanticRetrievalManager.can_maintain(p)]
  if not eligible:
    return False
  async with job_uow() as uow:
    if not await uow.jobs.try_admission_lock(SEMANTIC_MAINTAIN_JOB_TYPE):
      return True
    jobs = await uow.jobs.latest_and_open(SEMANTIC_MAINTAIN_JOB_TYPE)
    for job in jobs:
      if job.status == JobStatus.RUNNING:
        return True
      if job.status == JobStatus.PENDING and (
        job.parameters.get("profile") in eligible or job.parameters.get("automatic") is True
      ):
        return True
    # Keep one shared batch in flight, rotating after each admission.
    last = jobs[0].parameters.get("profile") if jobs else None
    profile = next((p for p in eligible if isinstance(last, int) and p > last), eligible[0])
    parameters = contracts.SemanticMaintainParameters(
      profile=profile, options=options, automatic=True
    )
    await JobManager.create_in_uow(
      SEMANTIC_MAINTAIN_JOB_TYPE, parameters.model_dump(mode="json"), uow=uow
    )
  await JobManager.notify_worker()
  return True
