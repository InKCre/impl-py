"""Deep runtime for typed durable background Jobs."""

import abc
import asyncio
import typing

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic

from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID
from inkcre_core.persistence.job.uow import JobUnitOfWork, job_uow
from inkcre_core.context import current_core
from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID
from inkcre_core.schemas.job import JobID, JobModel, JobStatus, JobTypeID, JobTypeModel
from inkcre_core.libs.obsrv.main import get_logger
from inkcre_core.libs.obsrv.telemetry import emit_event, operation
from inkcre_core.libs.obsrv.propagation import submission_context, submission_links
from opentelemetry.context import Context


LOGGER = get_logger().getChild(__name__)
ParametersTV = typing.TypeVar("ParametersTV", bound=pydantic.BaseModel)


class UnknownJobTypeError(ValueError):
  """A submitted exact Job type is absent from the deployment catalog."""


class _Execution:
  """One Core-owned task from admission through the final transaction."""

  phase: typing.Literal["preparing", "claiming", "running", "stopping", "closing"] = (
    "preparing"
  )
  task: asyncio.Task[bool]

  def stop(self) -> None:
    if self.phase == "claiming":
      # Learn the transaction outcome before deciding whether a terminal write is due.
      self.phase = "stopping"
    elif self.phase in ("preparing", "running"):
      self.phase = "stopping"
      if not self.task.cancelling():
        self.task.cancel()


class JobHandler(abc.ABC, typing.Generic[ParametersTV]):
  """One exact executable Job contract registered by its owning module."""

  type: typing.ClassVar[JobTypeID]
  description: typing.ClassVar[str]
  parameters_model: typing.ClassVar[type[pydantic.BaseModel]]
  default_timeout_seconds: typing.ClassVar[int]

  def __init_subclass__(
    cls,
    *,
    job_type: JobTypeID,
    description: str,
    parameters_model: type[ParametersTV],
    default_timeout_seconds: int,
    **kwargs,
  ) -> None:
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
  @abc.abstractmethod
  async def handle(cls, job: JobModel, parameters: ParametersTV) -> None:
    """Execute one already claimed Job."""
    ...


class JobManager:
  """Own Job Handler registration, typed creation, claim and terminal closure."""

  _handlers: dict[JobTypeID, type[JobHandler]] = {}

  @classmethod
  def register_handler(cls, handler: type[JobHandler]) -> None:
    existing = cls._handlers.get(handler.type)
    if existing is handler:
      return
    if existing is not None:
      raise ValueError(
        f"Job type {handler.type!r} is already handled by "
        f"{existing.__module__}.{existing.__qualname__}"
      )
    cls._handlers[handler.type] = handler

  @classmethod
  async def sync_job_types(cls) -> None:
    rows = []
    for handler in cls._handlers.values():
      builtin = BUILTIN_JOB_TYPES_BY_ID.get(handler.type)
      rows.append(
        dict(
          id=handler.type,
          description=builtin.description if builtin is not None else handler.description,
          parameters_schema=(
            builtin.parameters_schema
            if builtin is not None
            else handler.parameters_model.model_json_schema()
          ),
          default_timeout_seconds=(
            builtin.default_timeout_seconds
            if builtin is not None
            else handler.default_timeout_seconds
          ),
        )
      )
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
      span = observation.span
      carrier = submission_context()
      job = JobModel(
        type=job_type,
        parameters=normalized,
        timeout_seconds=effective_timeout,
        submission_traceparent=carrier["submission_traceparent"],
        submission_tracestate=carrier["submission_tracestate"],
      )
      job = await uow.jobs.create(job)
      span.set_attribute("inkcre.job.id", job.id or 0)
      # The composing use case still owns commit; this span only proves the flush.
      span.set_attribute("inkcre.job.write_phase", "flushed")
      return job

  @classmethod
  async def _prepare(
    cls,
    job: JobModel,
  ) -> tuple[type[JobHandler], pydantic.BaseModel] | None:
    handler = cls._handlers.get(job.type)
    if handler is None:
      return None
    parameters = handler.validate_parameters(job.parameters)
    return (handler, parameters) if await handler.can_handle(parameters) else None

  @classmethod
  async def get(cls, job_id: JobID) -> JobModel | None:
    async with job_uow() as uow:
      return await uow.jobs.get(job_id)

  @classmethod
  async def get_type(cls, type_: JobTypeID) -> JobTypeModel | None:
    async with job_uow() as uow:
      return await uow.jobs.get_type(type_)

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
  ) -> tuple[list[JobModel], JobID | None]:
    async with job_uow() as uow:
      return await uow.jobs.list_jobs(
        limit=limit, cursor=cursor, type_=type_, status=status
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
    running = {
      job_id: execution
      for job_id, execution in current_core().job_executions.items()
      if execution.phase == "running"
    }
    if running:
      async with job_uow() as uow:
        ids = await uow.jobs.abort_requests(tuple(running))
      for job_id in ids:
        if job_id is not None:
          running[job_id].stop()

  @classmethod
  def start(cls) -> None:
    current_core().accepting_jobs = True

  @classmethod
  async def shutdown(cls) -> None:
    """Stop admission and drain handlers before their Extension resources close."""
    core = current_core()
    core.accepting_jobs = False
    executions = tuple(core.job_executions.values())
    for execution in executions:
      execution.stop()
    await asyncio.gather(
      *(asyncio.shield(execution.task) for execution in executions), return_exceptions=True
    )

  @classmethod
  async def _claim(cls, job_id: JobID, execution: _Execution) -> JobModel | None:
    if execution.phase == "stopping":
      return None
    execution.phase = "claiming"
    async with job_uow() as uow:
      return await uow.jobs.claim(job_id)

  @classmethod
  async def _close(cls, execution: _Execution, job: JobModel, status: JobStatus) -> bool:
    if not status.terminal:
      raise ValueError("Job may close only to a terminal status")
    execution.phase = "closing"
    # Cleanup is independent of handler cancellation and cannot wait indefinitely.
    async with asyncio.timeout(10):
      async with job_uow() as uow:
        closed = await uow.jobs.close(job, status)
    if closed:
      emit_event(
        "job.closed", {"inkcre.job.id": job.id or 0, "inkcre.job.status": status.value}
      )
    return closed

  @classmethod
  def _schedule(cls, job_id: JobID, *, traced: bool) -> _Execution | None:
    core = current_core()
    if not core.accepting_jobs or job_id in core.job_executions:
      return None
    execution = _Execution()
    core.job_executions[job_id] = execution
    run = cls._run_traced if traced else cls._execute
    execution.task = asyncio.create_task(run(job_id, execution), name=f"job.{job_id}")
    execution.task.add_done_callback(lambda _: core.job_executions.pop(job_id))
    return execution

  @classmethod
  async def run(cls, job_id: JobID) -> bool:
    """Check local eligibility, atomically claim, then execute one Job."""
    execution = cls._schedule(job_id, traced=False)
    if execution is None:
      return False
    try:
      return await asyncio.shield(execution.task)
    except asyncio.CancelledError:
      caller = asyncio.current_task()
      if caller is not None and not caller.cancelling():
        # The Core cancelled preparation. No Job was claimed by this call.
        return False
      phase = execution.phase
      execution.stop()
      result = await asyncio.shield(execution.task)
      if phase == "running":
        # An interrupted handler has always reported a completed claim to run().
        return result
      # Caller timeouts during claim or close propagate after the write is safe.
      raise

  @classmethod
  async def _execute(cls, job_id: JobID, execution: _Execution) -> bool:
    candidate = await cls.get(job_id)
    if candidate is None or candidate.status != JobStatus.PENDING:
      return False
    try:
      prepared = await cls._prepare(candidate)
    except pydantic.ValidationError as error:
      # A broken persisted command must be visible as failed, not remain pending
      # forever. Unknown/unavailable handlers still leave work for another Peer.
      LOGGER.exception("Persisted Job parameters are invalid", extra={"job_id": job_id})
      claimed = await cls._claim(job_id, execution)
      if claimed is None:
        return False
      claimed.state = {**claimed.state, "error": str(error)}
      await cls._close(execution, claimed, JobStatus.FAILED)
      return True
    if prepared is None:
      return False

    claimed = await cls._claim(job_id, execution)
    if claimed is None:
      return False
    if execution.phase == "stopping":
      await cls._close(execution, claimed, JobStatus.ABORTED)
      return True
    execution.phase = "running"
    handler, parameters = prepared
    with operation(
      "job.execute",
      attributes={"inkcre.job.id": job_id},
      context=Context(),
      links=submission_links(claimed.submission_traceparent, claimed.submission_tracestate),
    ) as observation:
      span = observation.span
      emit_event("job.started", {"inkcre.job.id": job_id})
      try:
        async with asyncio.timeout(claimed.timeout_seconds):
          await handler.handle(claimed, parameters)
      except asyncio.CancelledError:
        LOGGER.info("Job execution aborted", extra={"job_id": job_id})
        observation.outcome = "cancelled"
        status = JobStatus.ABORTED
      except TimeoutError:
        LOGGER.warning("Job execution timed out", extra={"job_id": job_id})
        observation.outcome = "error"
        status = JobStatus.TIMED_OUT
      except Exception as error:
        LOGGER.exception("Job execution failed", extra={"job_id": job_id})
        observation.outcome = "error"
        span.set_attribute("error.type", type(error).__name__)
        claimed.state = {**claimed.state, "error": str(error)}
        status = JobStatus.FAILED
      else:
        status = JobStatus.FINISHED
      span.set_attribute("inkcre.job.status", status.value)
      await cls._close(execution, claimed, status)
    return True

  @classmethod
  async def expire_overdue(cls) -> int:
    """Use database time to close abandoned overdue running Jobs."""
    async with job_uow() as uow:
      return await uow.jobs.expire_overdue()

  @classmethod
  async def check(cls) -> None:
    """Schedule locally eligible pending Jobs and converge running timeouts."""
    core = current_core()
    if not core.accepting_jobs:
      return
    if cls._handlers:
      async with job_uow() as uow:
        pending_ids = await uow.jobs.pending_ids(tuple(cls._handlers))
      if not core.accepting_jobs:
        return
      for job_id in pending_ids:
        cls._schedule(job_id, traced=True)
    await cls.expire_overdue()

  @classmethod
  async def _run_traced(cls, job_id: JobID, execution: _Execution) -> bool:
    token = TRACE_ID.set(f"job.{job_id}")
    backend_token = ENABLE_LOG_BACKEND.set(True)
    try:
      return await cls._execute(job_id, execution)
    except Exception:
      LOGGER.exception("Scheduled Job failed", extra={"job_id": job_id})
      return False
    finally:
      TRACE_ID.reset(token)
      ENABLE_LOG_BACKEND.reset(backend_token)
