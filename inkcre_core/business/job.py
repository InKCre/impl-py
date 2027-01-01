import abc
import asyncio
import dataclasses
import typing

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic

from inkcre_core.database_contract.jobs import JobDefinition
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID, JobTypeProfile
from inkcre_core.persistence.job.uow import JobUnitOfWork, job_uow
from inkcre_core.context import current_core, execution_scope
from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID
from inkcre_core.libs.obsrv.database_traffic import database_traffic_scope
from inkcre_core.schemas.job import JobID, JobModel, JobStatus, JobTypeID, JobTypeModel
from inkcre_core.libs.obsrv.main import get_logger
from inkcre_core.libs.obsrv.telemetry import emit_event, job_scope, operation
from inkcre_core.libs.obsrv.propagation import submission_context, submission_links
from opentelemetry.context import Context


LOGGER = get_logger().getChild(__name__)
ParametersTV = typing.TypeVar("ParametersTV", bound=pydantic.BaseModel)


class UnknownJobTypeError(ValueError):
  """A submitted exact Job type is absent from the deployment catalog."""


@dataclasses.dataclass
class _Execution:
  task: asyncio.Task
  cancellation_requested: bool = False
  closing: bool = False

  def cancel(self) -> None:
    if not self.cancellation_requested and not self.closing:
      self.cancellation_requested = True
      if not self.task.cancelling():
        self.task.cancel()


class JobHandler(abc.ABC, typing.Generic[ParametersTV]):
  """One exact executable Job contract registered by its owning module."""

  type: typing.ClassVar[JobTypeID]
  description: typing.ClassVar[str]
  parameters_model: typing.ClassVar[type[pydantic.BaseModel]]
  default_timeout_seconds: typing.ClassVar[int]

  @typing.overload
  def __init_subclass__(cls, *, job_type: JobDefinition[ParametersTV]) -> None: ...

  @typing.overload
  def __init_subclass__(
    cls,
    *,
    job_type: JobTypeID,
    description: str,
    parameters_model: type[ParametersTV],
    default_timeout_seconds: int,
    **kwargs: object,
  ) -> None: ...

  def __init_subclass__(
    cls,
    *,
    job_type: JobTypeID | JobDefinition[ParametersTV],
    description: str | None = None,
    parameters_model: type[ParametersTV] | None = None,
    default_timeout_seconds: int | None = None,
    **kwargs: object,
  ) -> None:
    if isinstance(job_type, JobDefinition):
      if (
        description is not None
        or parameters_model is not None
        or default_timeout_seconds is not None
      ):
        raise TypeError("A Job definition already specifies all catalog fields")
      description = job_type.description
      parameters_model = job_type.parameters_model
      default_timeout_seconds = job_type.default_timeout_seconds
      job_type = job_type.id
    elif description is None or parameters_model is None or default_timeout_seconds is None:
      raise TypeError("A custom Job requires a description, parameter model and timeout")
    if default_timeout_seconds <= 0:
      raise ValueError("default_timeout_seconds must be positive")
    cls.type = job_type
    cls.description = description
    cls.parameters_model = parameters_model
    cls.default_timeout_seconds = default_timeout_seconds
    JobManager.register_handler(cls)
    super().__init_subclass__(**kwargs)

  @classmethod
  def validate_parameters(cls, parameters: dict[str, typing.Any]) -> ParametersTV:
    return typing.cast(ParametersTV, cls.parameters_model.model_validate(parameters))

  @classmethod
  async def normalize_parameters(
    cls, parameters: dict[str, typing.Any], uow: JobUnitOfWork
  ) -> dict[str, typing.Any]:
    """Validate a new Job/Cron input; owners may resolve nested catalog contracts.

    Execution restores the persisted model through validate_parameters instead;
    it does not repeat submission-only normalization.
    """
    del uow
    return cls.validate_parameters(parameters).model_dump(mode="json")

  @classmethod
  @abc.abstractmethod
  async def can_handle(cls, parameters: ParametersTV) -> bool:
    """Return whether this runtime can execute these parameters now."""
    ...

  @classmethod
  async def execution_owner(cls, parameters: ParametersTV) -> type | None:
    """Source jobs delegate to a different module than their generic handler."""
    return cls if await cls.can_handle(parameters) else None

  @classmethod
  @abc.abstractmethod
  async def handle(cls, job: JobModel, parameters: ParametersTV) -> None:
    """Execute one already claimed Job."""
    ...


class JobManager:
  """Own Job Handler registration, typed creation, claim and terminal closure."""

  _handlers: dict[JobTypeID, type[JobHandler]] = {}

  @classmethod
  def register_handler(cls, handler: type[JobHandler]) -> None:
    existing = cls._handlers.setdefault(handler.type, handler)
    if existing is not handler:
      raise ValueError(
        f"Job type {handler.type!r} is already handled by "
        f"{existing.__module__}.{existing.__qualname__}"
      )

  @classmethod
  async def sync_job_types(cls) -> None:
    rows = []
    for handler in cls._handlers.values():
      profile = BUILTIN_JOB_TYPES_BY_ID.get(handler.type) or JobTypeProfile(
        handler.type,
        handler.description,
        handler.parameters_model.model_json_schema(),
        handler.default_timeout_seconds,
      )
      rows.append(dataclasses.asdict(profile))
    async with job_uow() as uow:
      await uow.jobs.sync_types(rows)

  @classmethod
  async def normalize_parameters(
    cls,
    job_type: JobTypeID,
    parameters: dict[str, typing.Any],
    uow: JobUnitOfWork,
  ) -> dict[str, typing.Any]:
    handler = cls._handlers.get(job_type)
    if handler is not None:
      return await handler.normalize_parameters(parameters, uow)

    persisted_type = await uow.jobs.get_type(job_type)
    if persisted_type is None:
      raise UnknownJobTypeError(f"Unknown Job type: {job_type}")
    jsonschema.Draft202012Validator(persisted_type.parameters_schema).validate(parameters)
    return parameters

  @classmethod
  async def create(
    cls,
    job_type: JobTypeID,
    parameters: dict[str, typing.Any],
    timeout_seconds: int | None = None,
  ) -> JobModel:
    """Validate and persist one independent pending Job."""
    async with job_uow() as uow:
      job = await cls.create_in_uow(job_type, parameters, timeout_seconds, uow=uow)
    emit_event("job.submitted", {"inkcre.job.id": job.id or 0})
    return job

  @classmethod
  async def create_in_uow(
    cls,
    job_type: JobTypeID,
    parameters: dict[str, typing.Any],
    timeout_seconds: int | None = None,
    *,
    uow: JobUnitOfWork,
  ) -> JobModel:
    normalized = await cls.normalize_parameters(job_type, parameters, uow)
    persisted_type = await uow.jobs.get_type(job_type)
    if persisted_type is None:
      raise UnknownJobTypeError(f"Unknown Job type: {job_type}")
    effective_timeout = (
      persisted_type.default_timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    if effective_timeout <= 0:
      raise ValueError("Job timeout_seconds must be positive")

    with operation("job.submit") as observation:
      carrier = submission_context()
      job = JobModel(
        type=job_type,
        parameters=normalized,
        timeout_seconds=effective_timeout,
        submission_traceparent=carrier["submission_traceparent"],
        submission_tracestate=carrier["submission_tracestate"],
      )
      job = await uow.jobs.create(job)
      observation.attributes["inkcre.job.id"] = job.id or 0
      observation.attributes["inkcre.job.write_phase"] = "flushed"
      return job

  @classmethod
  async def get(cls, job_id: JobID) -> JobModel | None:
    async with job_uow() as uow:
      return await uow.jobs.get(job_id)

  @classmethod
  async def get_type(cls, type_: JobTypeID) -> JobTypeModel | None:
    async with job_uow() as uow:
      return await uow.jobs.get_type(type_)

  @classmethod
  async def recent_by_type(
    cls, types: tuple[JobTypeID, ...]
  ) -> dict[JobTypeID, list[JobModel]]:
    """Installed types mapped to their latest and most recent pending/running Jobs."""
    async with job_uow() as uow:
      return await uow.jobs.recent_by_type(types)

  @classmethod
  async def list_types(
    cls, *, limit: int | None = None, cursor: str | None = None
  ) -> tuple[list[JobTypeModel], str | None]:
    async with job_uow() as uow:
      return await uow.jobs.list_types(limit=limit, cursor=cursor)

  @classmethod
  async def list_jobs(
    cls,
    *,
    limit: int = 20,
    cursor: JobID | None = None,
    type_: JobTypeID | None = None,
    status: JobStatus | None = None,
    source: int | None = None,
  ) -> tuple[list[JobModel], JobID | None]:
    async with job_uow() as uow:
      return await uow.jobs.list_jobs(
        limit=limit, cursor=cursor, type_=type_, status=status, source=source
      )

  @classmethod
  async def notify_worker(cls) -> None:
    """Best-effort post-commit hint; scan failure cannot undo accepted work."""
    try:
      await cls.check()
    except Exception:
      LOGGER.exception("Job discovery hint failed; periodic discovery remains active")

  @classmethod
  async def abort(cls, job_id: JobID) -> JobModel | None:
    """Close pending work or request the executing Peer to stop running work."""
    async with job_uow() as uow:
      return await uow.jobs.abort(job_id)

  @classmethod
  async def check_abort_requests(cls) -> None:
    """Read this Peer's active abort requests in one batch."""
    if not current_core().active_jobs:
      return
    async with job_uow() as uow:
      ids = await uow.jobs.abort_requests(tuple(current_core().active_jobs))
    for job_id in ids:
      if job_id is None:
        continue
      execution = current_core().active_jobs.get(job_id)
      if execution is not None:
        execution.cancel()

  @classmethod
  def start(cls) -> None:
    current_core().accepting_jobs = True

  @classmethod
  async def shutdown(cls) -> None:
    """Stop admission and drain handlers before their Extension resources close."""
    current_core().accepting_jobs = False
    scheduled = tuple(current_core().pending_jobs.values())
    for task in scheduled:
      if not task.cancelling():
        task.cancel()
    executions = tuple(current_core().active_jobs.values())
    for execution in executions:
      execution.cancel()
    await asyncio.gather(
      *scheduled, *(item.task for item in executions), return_exceptions=True
    )
    current_core().pending_jobs.clear()

  @classmethod
  async def _claim(cls, job_id: JobID) -> JobModel | None:
    if not current_core().accepting_jobs:
      return None
    async with job_uow() as uow:
      return await uow.jobs.claim(job_id)

  @classmethod
  async def _close(cls, job: JobModel, status: JobStatus) -> bool:
    if not status.terminal:
      raise ValueError("Job may close only to a terminal status")
    execution = current_core().active_jobs.get(job.id) if job.id is not None else None
    if execution is not None:
      execution.closing = True
    async with asyncio.timeout(10):
      async with job_uow() as uow:
        closed = await uow.jobs.close(job, status)
    if closed:
      emit_event(
        "job.closed", {"inkcre.job.id": job.id or 0, "inkcre.job.status": status.value}
      )
    return closed

  @classmethod
  async def run(cls, job_id: JobID) -> bool:
    """Check local eligibility, atomically claim, then execute one Job."""
    if not current_core().accepting_jobs:
      return False
    candidate = await cls.get(job_id)
    if candidate is None or candidate.status != JobStatus.PENDING:
      return False
    handler = cls._handlers.get(candidate.type)
    if handler is None:
      return False
    try:
      parameters = handler.validate_parameters(candidate.parameters)
      owner = await handler.execution_owner(parameters)
    except pydantic.ValidationError as error:
      LOGGER.error("Persisted Job parameters are invalid", extra={"job_id": job_id})
      claimed = await cls._claim(job_id)
      if claimed is None:
        return False
      claimed.state = {
        **claimed.state,
        "error": type(error).__name__,
        "failure_code": "invalid_parameters",
      }
      await cls._close(claimed, JobStatus.FAILED)
      return True
    if owner is None:
      return False
    with execution_scope(owner) as admitted:
      if not admitted:
        return False
      return await cls._execute(job_id, handler, parameters)

  @classmethod
  async def _execute(
    cls, job_id: JobID, handler: type[JobHandler], parameters: pydantic.BaseModel
  ) -> bool:
    claimed = await cls._claim(job_id)
    if claimed is None:
      return False
    task = asyncio.current_task()
    assert task is not None
    current_core().active_jobs[job_id] = _Execution(task)
    with (
      job_scope(job_id),
      database_traffic_scope("job", claimed.type),
      operation(
        "job.execute",
        attributes={"inkcre.job.id": job_id},
        context=Context(),
        links=submission_links(
          claimed.submission_traceparent, claimed.submission_tracestate
        ),
      ) as observation,
    ):
      emit_event("job.started", {"inkcre.job.id": job_id})
      try:
        async with asyncio.timeout(claimed.timeout_seconds):
          await handler.handle(claimed, parameters)
      except asyncio.CancelledError:
        LOGGER.info("Job execution aborted", extra={"job_id": job_id})
        observation.outcome = "cancelled"
        observation.attributes["inkcre.job.status"] = "aborted"
        await cls._close(claimed, JobStatus.ABORTED)
      except TimeoutError as error:
        LOGGER.warning("Job execution timed out", extra={"job_id": job_id})
        failure = observation.fail(error)
        claimed.state = {**claimed.state, "failure": failure.attributes()}
        observation.attributes["inkcre.job.status"] = "timed_out"
        await cls._close(claimed, JobStatus.TIMED_OUT)
      except Exception as error:
        failure = observation.fail(error)
        observation.attributes["inkcre.job.status"] = "failed"
        LOGGER.error(
          "Job execution failed (job=%s, type=%s, category=%s, status=%s)",
          job_id,
          failure.error_type,
          failure.category,
          failure.status,
        )
        claimed.state = {
          **claimed.state,
          "error": failure.error_type,
          "failure": failure.attributes(),
        }
        await cls._close(claimed, JobStatus.FAILED)
      else:
        observation.attributes["inkcre.job.status"] = "finished"
        counts = claimed.state.get("counts")
        failed = sum(
          n
          for source in (claimed.state, counts)
          if isinstance(source, dict)
          for key in ("failed", "supplementary_failures")
          if type(n := source.get(key)) is int and n > 0
        )
        if failed:
          observation.outcome = "partial"
          observation.attributes["inkcre.job.failed"] = failed
        await cls._close(claimed, JobStatus.FINISHED)
      finally:
        current_core().active_jobs.pop(job_id, None)
    return True

  @classmethod
  async def expire_overdue(cls) -> int:
    """Use database time to close abandoned overdue running Jobs."""
    async with job_uow() as uow:
      return await uow.jobs.expire_overdue()

  @classmethod
  async def check_and_plan(cls) -> float | None:
    """Recover pending submissions and arm a deadline for abandoned executions."""
    await cls.check()
    async with job_uow() as uow:
      return await uow.jobs.next_timeout_seconds()

  @classmethod
  async def check(cls) -> None:
    """Schedule locally eligible pending Jobs and converge running timeouts."""
    if not current_core().accepting_jobs:
      return
    async with job_uow() as uow:
      pending = await uow.jobs.pending()

    for job in pending:
      if job.id is None or job.type not in cls._handlers:
        continue
      core = current_core()
      if job.id in core.pending_jobs or job.id in core.active_jobs:
        continue
      task = asyncio.create_task(cls._run_traced(job.id), name=f"job.{job.id}")
      core.pending_jobs[job.id] = task
      task.add_done_callback(
        lambda finished, job_id=job.id: core.pending_jobs.pop(job_id, None)
      )
    await cls.expire_overdue()

  @classmethod
  async def _run_traced(cls, job_id: JobID) -> bool:
    token = TRACE_ID.set(f"job.{job_id}")
    backend_token = ENABLE_LOG_BACKEND.set(True)
    try:
      return await cls.run(job_id)
    except Exception:
      LOGGER.exception("Scheduled Job failed", extra={"job_id": job_id})
      return False
    finally:
      TRACE_ID.reset(token)
      ENABLE_LOG_BACKEND.reset(backend_token)
