from __future__ import annotations

import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import croniter  # pyrefly: ignore[untyped-import]
import pydantic

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.job import JobManager
from inkcre_core.persistence.cron.uow import CronUnitOfWork, cron_uow
from inkcre_core.schemas.cron import CronForm, CronID, CronModel, CronUpdateForm
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.patch import MISSING
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.libs.obsrv.telemetry import operation, emit_event
from inkcre_core.validation import input_path


CRON_CONFIG_KEY = "core.cron"
CRON_CONFIG_SCHEMA_ID = "core.cron.config.v1"
LOGGER = DiagnosticLogger(f"inkcre.{__name__}")


class CronNotFoundError(LookupError):
  """A Cron template does not exist."""


class InvalidCronScheduleError(ValueError):
  """A submitted schedule is not a five-field UNIX Cron expression."""


class CronDeploymentConfig(pydantic.BaseModel, extra="forbid"):
  timezone: str = "UTC"

  @pydantic.field_validator("timezone")
  @classmethod
  def validate_timezone(cls, value: str) -> str:
    try:
      ZoneInfo(value)
    except ZoneInfoNotFoundError as error:
      raise ValueError("timezone must be an installed IANA timezone") from error
    return value


_CONFIG = DeploymentConfig(CRON_CONFIG_KEY, CRON_CONFIG_SCHEMA_ID, CronDeploymentConfig)


class InvalidCronTemplateError(ValueError):
  """A failed template must leave its complete transaction before discovery continues."""


def _check_schedule(schedule: str) -> None:
  if len(schedule.split()) != 5 or not croniter.croniter.is_valid(schedule):
    raise InvalidCronScheduleError(
      "Cron schedule must be a valid five-field UNIX expression"
    )


async def _require_cron(
  uow: CronUnitOfWork, cron_id: CronID, *, lock: bool = False
) -> CronModel:
  cron = await uow.crons.get(cron_id, lock=lock)
  if cron is None:
    raise CronNotFoundError(f"Cron {cron_id} does not exist")
  return cron


async def _save_template(
  uow: CronUnitOfWork, cron: CronModel, form: CronForm | CronUpdateForm
) -> CronModel:
  changes = form.model_dump()
  if form.schedule is not MISSING or form.enabled is True:
    _check_schedule(cron.schedule if form.schedule is MISSING else form.schedule)
  changes_job = form.job_type is not MISSING or form.job_parameters is not MISSING
  if changes_job or form.enabled is True:
    with input_path("job_parameters"):
      parameters = await JobManager.normalize_parameters(
        cron.job_type if form.job_type is MISSING else form.job_type,
        cron.job_parameters if form.job_parameters is MISSING else form.job_parameters,
        uow,
      )
    if form.job_parameters is not MISSING:
      changes["job_parameters"] = parameters
  for field, value in changes.items():
    setattr(cron, field, value)
  await uow.crons.save(cron)
  return cron


class CronManager:
  """Evaluate only the current minute and atomically create typed Jobs."""

  @classmethod
  async def _timezone(cls) -> ZoneInfo:
    config = await _CONFIG.get() or CronDeploymentConfig()
    return ZoneInfo(config.timezone)

  @classmethod
  async def check_and_plan(cls) -> float | None:
    """Revalidate due rules under their existing row locks, using database time."""
    timezone = await cls._timezone()
    async with cron_uow() as uow:
      rules = await uow.crons.schedules()
      now = await uow.crons.database_now()
    local = now.astimezone(timezone)
    delay = None
    matching = False
    for rule in rules:
      try:
        if croniter.croniter.match(rule, local):
          matching = True
        following = croniter.croniter(rule, local).get_next(datetime.datetime)
        seconds = (
          following.astimezone(datetime.UTC) - now.astimezone(datetime.UTC)
        ).total_seconds()
        delay = seconds if delay is None else min(delay, seconds)
      except (ValueError, KeyError):
        LOGGER.warning("Invalid persisted Cron schedule")
    if matching:
      await cls.check()
      # Preserve a second opportunity in the current minute after SKIP LOCKED.
      if local.second < 30:
        delay = 30.0 if delay is None else min(30.0, delay)
    return delay

  @classmethod
  async def check(cls) -> int:
    """Materialize each matching occurrence in one independent transaction."""
    async with cron_uow() as uow:
      cron_ids = await uow.crons.enabled_ids()
    timezone = await cls._timezone()
    created = 0
    for cron_id in cron_ids:
      try:
        with operation("cron.materialize", attributes={"inkcre.cron.id": cron_id}):
          created += await cls._materialize_occurrence(cron_id, timezone)
      except InvalidCronTemplateError:
        LOGGER.exception("Cron Job template is invalid", extra={"cron_id": cron_id})
    return created

  @staticmethod
  async def _materialize_occurrence(cron_id: CronID, timezone: ZoneInfo) -> int:
    async with cron_uow() as uow:
      cron = await uow.crons.get(cron_id, lock=True, skip_locked=True)
      if cron is None or not cron.enabled:
        return 0
      now = await uow.crons.database_now()
      occurrence = now.astimezone(datetime.UTC).replace(second=0, microsecond=0)
      try:
        matches = croniter.croniter.match(cron.schedule, occurrence.astimezone(timezone))
      except (ValueError, KeyError):
        LOGGER.exception("Invalid persisted Cron schedule", extra={"cron_id": cron.id})
        return 0
      if not matches or cron.last_scheduled_for == occurrence:
        return 0
      if cron.last_job is not None:
        last_job = await uow.jobs.get(cron.last_job)
        if last_job is not None and last_job.status in {
          JobStatus.PENDING,
          JobStatus.RUNNING,
        }:
          return 0
      try:
        job = await JobManager.create_in_uow(
          cron.job_type, cron.job_parameters, cron.job_timeout_seconds, uow=uow
        )
      except Exception as error:
        raise InvalidCronTemplateError(f"Invalid Cron {cron.id} template") from error
      cron.last_job = job.id
      cron.last_scheduled_for = occurrence
      await uow.crons.save(cron)
    emit_event("job.submitted", {"inkcre.job.id": job.id or 0, "inkcre.cron.id": cron_id})
    return 1

  @classmethod
  async def run_now(cls, cron_id: CronID) -> JobModel:
    """Create a Job from one Cron template without changing Cron progress."""
    async with cron_uow() as uow:
      cron = await _require_cron(uow, cron_id)
      job = await JobManager.create_in_uow(
        cron.job_type,
        cron.job_parameters,
        cron.job_timeout_seconds,
        uow=uow,
      )
    emit_event("job.submitted", {"inkcre.job.id": job.id or 0, "inkcre.cron.id": cron_id})
    return job

  @classmethod
  async def create(cls, form: CronForm) -> CronModel:
    """Validate and create one Cron template."""
    async with cron_uow() as uow:
      return await _save_template(uow, CronModel(), form)

  @classmethod
  async def update(cls, cron_id: CronID, form: CronForm) -> CronModel:
    """Validate and replace the editable fields of one Cron template."""
    async with cron_uow() as uow:
      cron = await _require_cron(uow, cron_id, lock=True)
      return await _save_template(uow, cron, form)

  @classmethod
  async def get(cls, cron_id: CronID) -> CronModel | None:
    async with cron_uow() as uow:
      return await uow.crons.get(cron_id)

  @classmethod
  async def list_crons(
    cls, *, limit: int | None = None, cursor: CronID | None = None
  ) -> tuple[list[CronModel], CronID | None]:
    async with cron_uow() as uow:
      return await uow.crons.list(limit=limit, cursor=cursor)

  @classmethod
  async def patch(cls, cron_id: CronID, form: CronUpdateForm) -> CronModel:
    async with cron_uow() as uow:
      cron = await _require_cron(uow, cron_id, lock=True)
      return await _save_template(uow, cron, form)

  @classmethod
  async def delete(cls, cron_id: CronID) -> bool:
    async with cron_uow() as uow:
      cron = await uow.crons.get(cron_id)
      if cron is None:
        return False
      await uow.crons.delete(cron)
      return True
