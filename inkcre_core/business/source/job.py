from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.job import JobHandler
from inkcre_core.context import can_execute
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceBackfillParameters, SourceCollectParameters
from inkcre_core.validation import input_path

from .main import SourceManager, _require_source


SOURCE_COLLECT_JOB_TYPE = contracts.SOURCE_COLLECT.id
SOURCE_BACKFILL_JOB_TYPE = contracts.SOURCE_BACKFILL.id


async def _normalize[P: SourceCollectParameters](
  cls: type[JobHandler[P]], parameters: dict[str, object], uow: JobUnitOfWork
) -> dict[str, object]:
  request = cls.validate_parameters(parameters)
  normalized = request.model_dump(mode="json")
  source = await _require_source(uow.sources, request.source)
  with input_path("config"):
    normalized["config"] = SourceManager.normalize_config(
      source.type,
      normalized["config"],
      await uow.sources.get_type(source.type),
      command=request.command,
    )
  return normalized


async def _owner(parameters: SourceCollectParameters) -> type | None:
  source = await SourceManager.get(parameters.source)
  if source is None:
    return None
  if parameters.command == "backfill" and not SourceManager.supports_backfill(source.type):
    return None
  return SourceManager.source_class(source.type)


async def _available(parameters: SourceCollectParameters) -> bool:
  owner = await _owner(parameters)
  return owner is not None and can_execute(owner)


class SourceCollectJobHandler(JobHandler[SourceCollectParameters]):
  definition = contracts.SOURCE_COLLECT
  normalize_parameters = classmethod(_normalize)
  execution_owner = staticmethod(_owner)
  can_handle = staticmethod(_available)

  @classmethod
  async def handle(cls, job: JobModel, parameters: SourceCollectParameters) -> None:
    source = await SourceManager.get_source_ins(parameters.source)
    config = source.validate_collect_config(parameters.config)
    await source.collect(job, config)


class SourceBackfillJobHandler(JobHandler[SourceBackfillParameters]):
  definition = contracts.SOURCE_BACKFILL
  normalize_parameters = classmethod(_normalize)
  execution_owner = staticmethod(_owner)
  can_handle = staticmethod(_available)

  @classmethod
  async def handle(cls, job: JobModel, parameters: SourceBackfillParameters) -> None:
    source = await SourceManager.get_source_ins(parameters.source)
    config = source.validate_backfill_config(parameters.config)
    await source.backfill(job, config)
