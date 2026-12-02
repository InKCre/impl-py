"""Exact lexical projection maintenance commands hosted by Jobs."""

import datetime

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.context import current_core
from inkcre_core.persistence.job.uow import job_uow
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import (
  LexicalMaintenanceJobParameters,
  LexicalMaintenanceOptions,
)

from .main import LexicalRetrievalManager


LEXICAL_MAINTAIN_JOB_TYPE = "core.feature_retrieval.lexical.maintain.v1"
LEXICAL_REBUILD_JOB_TYPE = "core.feature_retrieval.lexical.rebuild.v1"
LEXICAL_AUTO_MAINTAIN_JOB_TYPE = "core.feature_retrieval.lexical.maintain_automatic.v1"
_SWEEP_RETRY_DELAY = datetime.timedelta(minutes=5)


class LexicalMaintainJobHandler(
  JobHandler[LexicalMaintenanceJobParameters],
  job_type=LEXICAL_MAINTAIN_JOB_TYPE,
  description="Maintain missing or stale Block lexical projection records.",
  parameters_model=LexicalMaintenanceJobParameters,
  default_timeout_seconds=900,
):
  @classmethod
  async def can_handle(cls, parameters: LexicalMaintenanceJobParameters) -> bool:
    del parameters
    return bool(ResolverManager.RESOLVER_CLS)

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: LexicalMaintenanceJobParameters,
  ) -> None:
    report = await LexicalRetrievalManager.maintain(parameters.options)
    job.state = report.model_dump(mode="json")


class LexicalRebuildJobHandler(
  JobHandler[LexicalMaintenanceJobParameters],
  job_type=LEXICAL_REBUILD_JOB_TYPE,
  description="Rebuild Block lexical records present before invocation.",
  parameters_model=LexicalMaintenanceJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: LexicalMaintenanceJobParameters) -> bool:
    del parameters
    return bool(ResolverManager.RESOLVER_CLS)

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: LexicalMaintenanceJobParameters,
  ) -> None:
    report = await LexicalRetrievalManager.rebuild(parameters.options)
    job.state = report.model_dump(mode="json")


class LexicalAutoMaintainJobHandler(
  JobHandler[LexicalMaintenanceJobParameters],
  job_type=LEXICAL_AUTO_MAINTAIN_JOB_TYPE,
  description="Index existing Block content as part of the automatic lexical sweep.",
  parameters_model=LexicalMaintenanceJobParameters,
  default_timeout_seconds=900,
):
  @classmethod
  async def can_handle(cls, parameters: LexicalMaintenanceJobParameters) -> bool:
    del parameters
    return bool(ResolverManager.RESOLVER_CLS)

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: LexicalMaintenanceJobParameters,
  ) -> None:
    report = await LexicalRetrievalManager.maintain(
      parameters.options, materialize_missing=False
    )
    job.state = report.model_dump(mode="json")


async def schedule_automatic_lexical_maintenance() -> JobModel | None:
  """Queue one shared bounded batch and resume the previous sweep across restarts."""
  if not current_core().accepting_jobs or not ResolverManager.RESOLVER_CLS:
    return None
  if not await LexicalRetrievalManager.has_missing_or_stale_projection():
    return None

  async with job_uow() as uow:
    if not await uow.jobs.try_admission_lock(LEXICAL_AUTO_MAINTAIN_JOB_TYPE):
      return None
    jobs, _ = await uow.jobs.list_jobs(
      limit=1, cursor=None, type_=LEXICAL_AUTO_MAINTAIN_JOB_TYPE, status=None
    )
    after_block = 0
    if jobs:
      previous = jobs[0]
      if previous.status in (JobStatus.PENDING, JobStatus.RUNNING):
        return None
      if previous.status == JobStatus.FINISHED:
        after_block = previous.state.get("next_after_block") or 0
      else:
        after_block = LexicalMaintenanceJobParameters.model_validate(
          previous.parameters
        ).options.after_block
      if previous.closed_at is not None and (
        after_block == 0 or previous.status != JobStatus.FINISHED
      ):
        if await uow.jobs.database_now() < previous.closed_at + _SWEEP_RETRY_DELAY:
          return None
    parameters = LexicalMaintenanceJobParameters(
      options=LexicalMaintenanceOptions(after_block=after_block)
    )
    job = await JobManager.create_in_uow(
      LEXICAL_AUTO_MAINTAIN_JOB_TYPE, parameters.model_dump(mode="json"), uow=uow
    )
  await JobManager.notify_worker()
  return job
