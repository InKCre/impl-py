from inkcre_core.business.job import JobHandler
from inkcre_core.context import can_execute
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import (
  SourceBackfillParameters,
  SourceCollectParameters,
)

from inkcre_core.validation import input_path

from .main import SourceManager, SourceNotFoundError


SOURCE_COLLECT_JOB_TYPE = "core.source.collect.v1"
SOURCE_BACKFILL_JOB_TYPE = "core.source.backfill.v1"


async def _owner(parameters: SourceCollectParameters) -> type | None:
  source = await SourceManager.get(parameters.source)
  if source is None:
    return None
  if isinstance(
    parameters, SourceBackfillParameters
  ) and not SourceManager.supports_backfill(source.type):
    return None
  return SourceManager.source_class(source.type)


async def _available(parameters: SourceCollectParameters) -> bool:
  owner = await _owner(parameters)
  return owner is not None and can_execute(owner)


class SourceCollectJobHandler(
  JobHandler[SourceCollectParameters],
  job_type=SOURCE_COLLECT_JOB_TYPE,
  description="Run one ordinary collection command for a configured Source.",
  parameters_model=SourceCollectParameters,
  default_timeout_seconds=300,
):
  @classmethod
  async def normalize_parameters(cls, parameters: dict, uow: JobUnitOfWork) -> dict:
    normalized = await super().normalize_parameters(parameters, uow)
    source = await uow.sources.get(normalized["source"])
    if source is None:
      raise SourceNotFoundError(f"Source {normalized['source']} does not exist")
    with input_path("config"):
      normalized["config"] = SourceManager.normalize_config(
        source.type,
        normalized["config"],
        await uow.sources.get_type(source.type),
        command="collect",
      )
    return normalized

  execution_owner = staticmethod(_owner)
  can_handle = staticmethod(_available)

  @classmethod
  async def handle(cls, job: JobModel, parameters: SourceCollectParameters) -> None:
    source = await SourceManager.get_source_ins(parameters.source)
    config = source.validate_collect_config(parameters.config)
    await source.collect(job, config)


class SourceBackfillJobHandler(
  JobHandler[SourceBackfillParameters],
  job_type=SOURCE_BACKFILL_JOB_TYPE,
  description="Run one exact historical collection command for a configured Source.",
  parameters_model=SourceBackfillParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def normalize_parameters(cls, parameters: dict, uow: JobUnitOfWork) -> dict:
    normalized = await super().normalize_parameters(parameters, uow)
    source = await uow.sources.get(normalized["source"])
    if source is None:
      raise SourceNotFoundError(f"Source {normalized['source']} does not exist")
    with input_path("config"):
      normalized["config"] = SourceManager.normalize_config(
        source.type,
        normalized["config"],
        await uow.sources.get_type(source.type),
        command="backfill",
      )
    return normalized

  execution_owner = staticmethod(_owner)
  can_handle = staticmethod(_available)

  @classmethod
  async def handle(cls, job: JobModel, parameters: SourceBackfillParameters) -> None:
    source = await SourceManager.get_source_ins(parameters.source)
    config = source.validate_backfill_config(parameters.config)
    await source.backfill(job, config)
