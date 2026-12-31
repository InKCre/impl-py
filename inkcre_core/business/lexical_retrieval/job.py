import datetime

from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.context import current_core
from inkcre_core.persistence.job.uow import job_uow
from inkcre_core.persistence.lexical_retrieval.uow import lexical_read_uow
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import (
  LexicalMaintenanceJobParameters,
)

from .main import LexicalRetrievalManager


LEXICAL_MAINTAIN_JOB_TYPE = contracts.LEXICAL_MAINTAIN.id
LEXICAL_REBUILD_JOB_TYPE = contracts.LEXICAL_REBUILD.id
LEXICAL_AUTO_MAINTAIN_JOB_TYPE = contracts.LEXICAL_AUTO_MAINTAIN.id
_JOB_RETRY_DELAY = datetime.timedelta(minutes=5)


async def _can_index(parameters: LexicalMaintenanceJobParameters) -> bool:
  return bool(ResolverManager.RESOLVER_CLS)


class LexicalMaintainJobHandler(JobHandler[LexicalMaintenanceJobParameters]):
  definition = contracts.LEXICAL_MAINTAIN
  can_handle = staticmethod(_can_index)

  @classmethod
  async def handle(cls, job: JobModel, parameters: LexicalMaintenanceJobParameters) -> None:
    report = await LexicalRetrievalManager.maintain(parameters.options)
    job.state = report.model_dump(mode="json")


class LexicalRebuildJobHandler(JobHandler[LexicalMaintenanceJobParameters]):
  definition = contracts.LEXICAL_REBUILD
  can_handle = staticmethod(_can_index)

  @classmethod
  async def handle(cls, job: JobModel, parameters: LexicalMaintenanceJobParameters) -> None:
    report = await LexicalRetrievalManager.rebuild(parameters.options)
    job.state = report.model_dump(mode="json")


class LexicalAutoMaintainJobHandler(JobHandler[LexicalMaintenanceJobParameters]):
  definition = contracts.LEXICAL_AUTO_MAINTAIN
  can_handle = staticmethod(_can_index)

  @classmethod
  async def handle(cls, job: JobModel, parameters: LexicalMaintenanceJobParameters) -> None:
    report = await LexicalRetrievalManager.maintain(parameters.options, automatic=True)
    job.state = report.model_dump(mode="json")


async def schedule_automatic_lexical_maintenance() -> JobModel | None:
  result = await _automatic_batch()
  return result if isinstance(result, JobModel) else None


async def maintain_index(interval: int) -> float | None:
  """Complete additional batches or deferred retries without empty periodic reads."""
  result = await _automatic_batch()
  if isinstance(result, datetime.timedelta):
    return result.total_seconds()
  return interval if result is not None else None


async def _automatic_batch() -> JobModel | datetime.timedelta | None:
  """Only the current projections and their retry times determine eligibility."""
  if not current_core().accepting_jobs or not ResolverManager.RESOLVER_CLS:
    return None
  async with lexical_read_uow() as repository:
    delay = await repository.next_delay(tuple(ResolverManager.RESOLVER_CLS))
  if delay is None or delay > datetime.timedelta():
    return delay
  async with job_uow() as uow:
    if not await uow.jobs.try_admission_lock(LEXICAL_AUTO_MAINTAIN_JOB_TYPE):
      return datetime.timedelta(minutes=1)
    jobs = await uow.jobs.latest_and_open(LEXICAL_AUTO_MAINTAIN_JOB_TYPE)
    if any(not job.status.terminal for job in jobs):
      return datetime.timedelta(minutes=1)
    if jobs and jobs[0].status != JobStatus.FINISHED and jobs[0].closed_at:
      elapsed = await uow.jobs.database_now() - jobs[0].closed_at
      if elapsed < _JOB_RETRY_DELAY:
        return _JOB_RETRY_DELAY - elapsed
    job = await JobManager.create_in_uow(LEXICAL_AUTO_MAINTAIN_JOB_TYPE, {}, uow=uow)
  await JobManager.notify_worker()
  return job
