import datetime

from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.context import current_core
from inkcre_core.persistence.job.uow import job_uow
from inkcre_core.persistence.lexical_retrieval.uow import lexical_read_uow
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.info_base.read_failure import DEFERRED_HTTP_REASONS
from inkcre_core.schemas.lexical_retrieval import (
  LexicalMaintenanceJobParameters,
  LexicalMaintenanceOptions,
)

from .main import LexicalRetrievalManager


LEXICAL_MAINTAIN_JOB_TYPE = contracts.LEXICAL_MAINTAIN.id
LEXICAL_REBUILD_JOB_TYPE = contracts.LEXICAL_REBUILD.id
LEXICAL_AUTO_MAINTAIN_JOB_TYPE = contracts.LEXICAL_AUTO_MAINTAIN.id
_SWEEP_RETRY_DELAY = datetime.timedelta(minutes=5)
_EXTERNAL_RETRY_DELAY = datetime.timedelta(hours=6)


async def _can_index(parameters: LexicalMaintenanceJobParameters) -> bool:
  return bool(ResolverManager.RESOLVER_CLS)


class LexicalMaintainJobHandler(
  JobHandler[LexicalMaintenanceJobParameters], job_type=contracts.LEXICAL_MAINTAIN
):
  can_handle = staticmethod(_can_index)

  @classmethod
  async def handle(cls, job: JobModel, parameters: LexicalMaintenanceJobParameters) -> None:
    report = await LexicalRetrievalManager.maintain(parameters.options)
    job.state = report.model_dump(mode="json")


class LexicalRebuildJobHandler(
  JobHandler[LexicalMaintenanceJobParameters], job_type=contracts.LEXICAL_REBUILD
):
  can_handle = staticmethod(_can_index)

  @classmethod
  async def handle(cls, job: JobModel, parameters: LexicalMaintenanceJobParameters) -> None:
    report = await LexicalRetrievalManager.rebuild(parameters.options)
    job.state = report.model_dump(mode="json")


class LexicalAutoMaintainJobHandler(
  JobHandler[LexicalMaintenanceJobParameters], job_type=contracts.LEXICAL_AUTO_MAINTAIN
):
  can_handle = staticmethod(_can_index)

  @classmethod
  async def handle(cls, job: JobModel, parameters: LexicalMaintenanceJobParameters) -> None:
    report = await LexicalRetrievalManager.maintain(
      parameters.options, materialize_missing=False
    )
    job.state = report.model_dump(mode="json")


def _only_unchanged_http_failures(
  previous: JobModel, pending: dict[int, datetime.datetime]
) -> bool:
  if (
    previous.status != JobStatus.FINISHED
    or len(pending) > LexicalMaintenanceOptions().diagnostic_limit
  ):
    return False
  blocked = {
    item["block"]
    for item in previous.state.get("diagnostics", ())
    if item.get("outcome") == "failed" and item.get("reason") in DEFERRED_HTTP_REASONS
  }
  return all(
    identity in blocked and updated < previous.created_at
    for identity, updated in pending.items()
  )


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
  """Queue one shared bounded batch and resume the previous sweep across restarts."""
  if not current_core().accepting_jobs or not ResolverManager.RESOLVER_CLS:
    return None
  # One extra identity prevents a truncated diagnostic list from hiding other work.
  async with lexical_read_uow() as repository:
    pending = await repository.pending_versions(
      LexicalMaintenanceOptions().diagnostic_limit + 1
    )
  if not pending:
    return None

  async with job_uow() as uow:
    if not await uow.jobs.try_admission_lock(LEXICAL_AUTO_MAINTAIN_JOB_TYPE):
      return datetime.timedelta(minutes=1)
    jobs, _ = await uow.jobs.list_jobs(
      limit=1, cursor=None, type_=LEXICAL_AUTO_MAINTAIN_JOB_TYPE, status=None
    )
    after_block = 0
    if jobs:
      previous = jobs[0]
      if previous.status in (JobStatus.PENDING, JobStatus.RUNNING):
        return datetime.timedelta(minutes=1)
      if previous.status == JobStatus.FINISHED:
        after_block = previous.state.get("next_after_block") or 0
      else:
        after_block = LexicalMaintenanceJobParameters.model_validate(
          previous.parameters
        ).options.after_block
      if previous.closed_at is not None and (
        after_block == 0 or previous.status != JobStatus.FINISHED
      ):
        elapsed = await uow.jobs.database_now() - previous.closed_at
        # Retry delays protect unchanged failures. Do not hide a new or edited
        # Block for another sweep just because the previous sweep finished.
        fresh = previous.status == JobStatus.FINISHED and any(
          updated >= previous.created_at for updated in pending.values()
        )
        if not fresh and elapsed < _SWEEP_RETRY_DELAY:
          return _SWEEP_RETRY_DELAY - elapsed
        if elapsed < _EXTERNAL_RETRY_DELAY and _only_unchanged_http_failures(
          previous, pending
        ):
          return _EXTERNAL_RETRY_DELAY - elapsed
    parameters = LexicalMaintenanceJobParameters(
      options=LexicalMaintenanceOptions(after_block=after_block)
    )
    job = await JobManager.create_in_uow(
      LEXICAL_AUTO_MAINTAIN_JOB_TYPE, parameters.model_dump(mode="json"), uow=uow
    )
  await JobManager.notify_worker()
  return job
