import abc
import asyncio
import dataclasses
import typing

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic

from inkcre_core.configuration import input_model
from inkcre_core.database_contract.jobs import (
  JobDefinition,
  SOURCE_COLLECT,
  SOURCE_BACKFILL,
)
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID, JobTypeProfile
from inkcre_core.persistence.job.uow import JobUnitOfWork, job_uow
from inkcre_core.context import current_core, execution_scope, publishes, can_execute
from inkcre_core.libs.obsrv.log_record import logging_scope
from inkcre_core.libs.obsrv.database_traffic import database_traffic_scope
from inkcre_core.schemas.job import JobID, JobModel, JobStatus, JobTypeID, JobTypeModel
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.libs.obsrv.telemetry import Operation, emit_event, operation
from inkcre_core.libs.obsrv.propagation import submission_context, submission_links
from opentelemetry.context import Context


LOGGER = DiagnosticLogger(f"inkcre.{__name__}")
ParametersTV = typing.TypeVar("ParametersTV", bound=pydantic.BaseModel)


class UnknownJobTypeError(ValueError):
  """A submitted exact Job type is absent from the deployment catalog."""


def _failure_message(error: Exception) -> str:
  try:
    return str(error)
  except Exception:
    return type(error).__name__


class JobHandler(abc.ABC, typing.Generic[ParametersTV]):
  """One exact executable Job contract registered by its owning module."""

  definition: JobDefinition[ParametersTV]
  type: typing.ClassVar[JobTypeID]
  description: typing.ClassVar[str]
  parameters_model: typing.ClassVar[type[pydantic.BaseModel]]
  default_timeout_seconds: typing.ClassVar[int]

  def __init_subclass__(
    cls,
    *,
    job_type: JobTypeID | JobDefinition[ParametersTV] | None = None,
    description: str | None = None,
    parameters_model: type[ParametersTV] | None = None,
    default_timeout_seconds: int | None = None,
    **kwargs: object,
  ) -> None:
    # A subclass must opt into its own contract, never inherit a registration.
    declared = vars(cls).get("definition")
    if job_type is not None and declared is not None:
      raise TypeError("Specify a Job definition or job_type, not both")
    if isinstance(job_type, str):
      if description is None or default_timeout_seconds is None:
        raise TypeError("A custom Job requires a description and timeout")
      spec = JobDefinition(
        job_type,
        description,
        input_model(cls, JobHandler, parameters_model),
        default_timeout_seconds,
      )
    else:
      spec = job_type or declared
      if not isinstance(spec, JobDefinition):
        raise TypeError("A Job handler requires a definition")
      input_model(cls, JobHandler, spec.parameters_model)
      if (description, parameters_model, default_timeout_seconds) != (None, None, None):
        raise TypeError("A Job definition already specifies all catalog fields")
    if spec.default_timeout_seconds <= 0:
      raise ValueError("default_timeout_seconds must be positive")
    setattr(cls, "definition", spec)
    # Compatibility attributes for SDK consumers. Dispatch reads only the contract.
    cls.type = spec.id
    cls.description = spec.description
    cls.parameters_model = spec.parameters_model
    cls.default_timeout_seconds = spec.default_timeout_seconds
    JobManager.register_handler(cls)
    super().__init_subclass__(**kwargs)

  @classmethod
  def contract(cls) -> JobDefinition[ParametersTV]:
    # ClassVar cannot contain the handler's type parameter.
    return vars(cls)["definition"]

  @classmethod
  def validate_parameters(cls, parameters: dict[str, object]) -> ParametersTV:
    return cls.contract().parameters_model.model_validate(parameters)

  @classmethod
  async def normalize_parameters(
    cls, parameters: dict[str, object], uow: JobUnitOfWork
  ) -> dict[str, object]:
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


async def _require_job_type(job_type: JobTypeID, uow: JobUnitOfWork) -> JobTypeModel:
  persisted_type = await uow.jobs.get_type(job_type)
  if persisted_type is None:
    raise UnknownJobTypeError(f"Unknown Job type: {job_type}")
  return persisted_type


class JobManager:
  """Own Job Handler registration, typed creation, claim and terminal closure."""

  _handlers: dict[JobTypeID, type[JobHandler]] = {}

  @classmethod
  def register_handler(cls, handler: type[JobHandler]) -> None:
    job_type = handler.contract().id
    existing = cls._handlers.setdefault(job_type, handler)
    if existing is not handler:
      raise ValueError(
        f"Job type {job_type!r} is already handled by "
        f"{existing.__module__}.{existing.__qualname__}"
      )

  @classmethod
  async def sync_job_types(cls) -> None:
    """Publish custom handlers. Built-ins belong to the deployment's database contract."""
    rows = [
      dataclasses.asdict(JobTypeProfile.from_definition(handler.contract()))
      for job_type, handler in cls._handlers.items()
      if job_type not in BUILTIN_JOB_TYPES_BY_ID and publishes(handler)
    ]
    if rows:
      async with job_uow() as uow:
        await uow.jobs.sync_types(rows)

  @classmethod
  async def normalize_parameters(
    cls,
    job_type: JobTypeID,
    parameters: dict[str, object],
    uow: JobUnitOfWork,
  ) -> dict[str, object]:
    normalized, _ = await cls._prepare_parameters(job_type, parameters, uow)
    return normalized

  @classmethod
  async def _prepare_parameters(
    cls,
    job_type: JobTypeID,
    parameters: dict[str, object],
    uow: JobUnitOfWork,
  ) -> tuple[dict[str, object], JobTypeModel | None]:
    """Keep the catalog row when it supplied the parameter schema."""
    handler = cls._handlers.get(job_type)
    if handler is not None:
      return await handler.normalize_parameters(parameters, uow), None

    persisted_type = await _require_job_type(job_type, uow)
    jsonschema.Draft202012Validator(persisted_type.parameters_schema).validate(parameters)
    return parameters, persisted_type

  @classmethod
  async def create(
    cls,
    job_type: JobTypeID,
    parameters: dict[str, object],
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
    parameters: dict[str, object],
    timeout_seconds: int | None = None,
    *,
    uow: JobUnitOfWork,
  ) -> JobModel:
    normalized, catalog = await cls._prepare_parameters(job_type, parameters, uow)
    persisted_type = catalog or await _require_job_type(job_type, uow)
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
      observation.set_attribute("inkcre.job.id", job.id or 0)
      observation.set_attribute("inkcre.job.write_phase", "flushed")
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
    active = current_core().active_jobs
    if not active:
      return
    async with job_uow() as uow:
      ids = await uow.jobs.abort_requests(tuple(active))
    for job_id in ids:
      if job_id is not None and (execution := active.get(job_id)):
        execution.cancel()

  @classmethod
  def start(cls) -> None:
    current_core().accepting_jobs = True

  @classmethod
  async def shutdown(cls) -> None:
    """Stop admission and drain handlers before their Extension resources close."""
    core = current_core()
    core.accepting_jobs = False
    executions = tuple(core.active_jobs.values())
    for execution in executions:
      execution.cancel()
    if executions:
      await asyncio.wait([item.task for item in executions])

  @classmethod
  async def _pending(cls, job_id: JobID | None = None):
    types = [name for name, handler in cls._handlers.items() if can_execute(handler)]
    if not types or not current_core().accepting_jobs:
      return []
    sources = []
    if SOURCE_COLLECT.id in types or SOURCE_BACKFILL.id in types:
      # Importing the Source SDK registers its handlers. Discovery must not do that.
      from inkcre_core.business.source import SourceManager

      sources = SourceManager.active_types()
    async with job_uow() as uow:
      return await uow.jobs.pending(types, sources, job_id)

  @classmethod
  def _start(
    cls, job_id: JobID | None, kind: str, parameters: dict[str, object]
  ) -> "_Execution | None":
    core = current_core()
    if not core.accepting_jobs or job_id is None or job_id in core.active_jobs:
      return None
    handler = cls._handlers.get(kind)
    if handler is None:
      return None
    execution = _Execution(job_id, handler, parameters)
    core.active_jobs[job_id] = execution
    execution.task.add_done_callback(lambda _: core.active_jobs.pop(job_id))
    return execution

  @classmethod
  async def run(cls, job_id: JobID) -> bool:
    """Await just this Job. Shutdown must never cancel or drain the caller's task."""
    pending = await cls._pending(job_id)
    if not pending:
      return False
    execution = cls._start(*pending[0])
    return execution is not None and await execution.wait()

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
    """Discovery already read the inputs. Only a successful claim permits execution."""
    pending = await cls._pending()
    if not current_core().accepting_jobs:
      return
    for job_id, kind, parameters in pending:
      with logging_scope(f"job.{job_id}", enable_backend=True):
        if execution := cls._start(job_id, kind, parameters):
          execution.task.add_done_callback(_report_failure)
    await cls.expire_overdue()


def _report_failure(task: asyncio.Task[bool]) -> None:
  if not task.cancelled():
    try:
      task.result()
    except Exception:
      LOGGER.exception("Job execution task failed")


class _Execution:
  """One Core-owned task. Only discovery and the handler are interruptible."""

  def __init__(
    self, job_id: JobID, handler: type[JobHandler], parameters: dict[str, object]
  ):
    self.phase: typing.Literal["interruptible", "committing", "stopping"] = "interruptible"
    self.task = asyncio.create_task(
      self._run(job_id, handler, parameters), name=f"job.{job_id}"
    )

  def cancel(self) -> None:
    if self.phase == "interruptible" and not self.task.cancelling():
      self.task.cancel()
    self.phase = "stopping"

  async def wait(self) -> bool:
    # A cancelled waiter must not interrupt the claim or the terminal write.
    try:
      await asyncio.wait((self.task,))
    except asyncio.CancelledError:
      self.cancel()
      self.task.add_done_callback(_report_failure)
      await asyncio.wait((self.task,))
      raise
    if self.task.cancelled() and self.phase == "stopping":
      return False
    return self.task.result()

  async def _run[P: pydantic.BaseModel](
    self, job_id: JobID, handler: type[JobHandler[P]], raw: dict[str, object]
  ) -> bool:
    try:
      parameters = handler.validate_parameters(raw)
    except pydantic.ValidationError as error:
      owner, parameters = handler, error
    else:
      owner = await handler.execution_owner(parameters)
    if owner is None:
      return False
    with execution_scope(owner) as admitted:
      return admitted and await self._execute(job_id, handler, parameters)

  async def _execute[P: pydantic.BaseModel](
    self,
    job_id: JobID,
    handler: type[JobHandler[P]],
    parameters: P | pydantic.ValidationError,
  ) -> bool:
    if self.phase == "stopping":
      return False
    self.phase = "committing"
    async with job_uow() as uow:
      job = await uow.jobs.claim(
        job_id,
        invalid_for=handler.contract().parameters_model.model_json_schema()
        if isinstance(parameters, pydantic.ValidationError)
        else None,
      )
    if job is None:
      return False
    with (
      database_traffic_scope("job", job.type),
      operation(
        "job.execute",
        attributes={"inkcre.job.id": job_id},
        context=Context(),
        links=submission_links(job.submission_traceparent, job.submission_tracestate),
      ) as observation,
    ):
      status = await self._handle(job, handler, parameters, observation)
      async with asyncio.timeout(10):
        async with job_uow() as uow:
          closed = await uow.jobs.close(job, status)
      if closed:
        emit_event(
          "job.closed", {"inkcre.job.id": job_id, "inkcre.job.status": status.value}
        )
      observation.set_attribute("inkcre.job.status", status.value)
    return True

  async def _handle[P: pydantic.BaseModel](
    self,
    job: JobModel,
    handler: type[JobHandler[P]],
    parameters: P | pydantic.ValidationError,
    observation: Operation,
  ) -> JobStatus:
    if isinstance(parameters, pydantic.ValidationError):
      job.state = {
        **job.state,
        "error": _failure_message(parameters),
        "failure_code": "invalid_parameters",
      }
      observation.outcome = "error"
      return JobStatus.FAILED
    if self.phase == "stopping":
      observation.outcome = "cancelled"
      return JobStatus.ABORTED
    self.phase = "interruptible"
    emit_event("job.started", {"inkcre.job.id": job.id or 0})
    try:
      async with asyncio.timeout(job.timeout_seconds):
        await handler.handle(job, parameters)
    except asyncio.CancelledError:
      observation.outcome = "cancelled"
      LOGGER.info("Job execution aborted", extra={"job_id": job.id})
      return JobStatus.ABORTED
    except TimeoutError:
      observation.outcome = "error"
      LOGGER.warning("Job execution timed out", extra={"job_id": job.id})
      return JobStatus.TIMED_OUT
    except Exception as error:
      observation.outcome = "error"
      observation.set_attribute("error.type", type(error).__name__)
      job.state = {**job.state, "error": _failure_message(error)}
      LOGGER.exception("Job execution failed", extra={"job_id": job.id})
      return JobStatus.FAILED
    finally:
      self.phase = "committing"
    return JobStatus.FINISHED
