import asyncio
import uuid
from types import new_class
from typing import assert_type

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import pytest
from sqlmodel import delete

from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.database_contract.jobs import (
  AGENT_QUERY,
  MATERIAL_SUMMARY,
  AgentQueryJobParameters,
)
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.persistence.source.repository import SourceRepository
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.schemas.source import SourceModel, SourceTypesModel
from tests.database import TestSession


def test_serving_peer_binds_every_builtin_to_its_catalog_model():
  import run

  for key, profile in BUILTIN_JOB_TYPES_BY_ID.items():
    handler = run.JobManager._handlers[key]
    assert handler.parameters_model.model_json_schema() == profile.parameters_schema
    assert handler.default_timeout_seconds == profile.default_timeout_seconds


def test_job_definition_is_also_the_decoder_for_legacy_registration(monkeypatch):
  monkeypatch.setattr(JobManager, "_handlers", {})

  class Query(JobHandler[AgentQueryJobParameters], job_type=AGENT_QUERY): ...

  request = assert_type(
    Query.validate_parameters({"sink": 9, "query": "test"}), AgentQueryJobParameters
  )
  assert isinstance(request, AgentQueryJobParameters)
  with pytest.raises(ValueError, match="already handled"):

    class Duplicate(Query):
      definition = AGENT_QUERY


def test_custom_job_rejects_a_conflicting_model():
  class Input(pydantic.BaseModel):
    count: int

  # A dynamically built extension can bypass the type check at declaration time.
  for options, body in (({"job_type": AGENT_QUERY}, {}), ({}, {"definition": AGENT_QUERY})):
    with pytest.raises(TypeError, match="expects Input"):
      new_class("Mismatch", (JobHandler[Input],), options, lambda ns: ns.update(body))


@pytest.fixture
async def double(monkeypatch, job_execution):
  kind = f"test.{uuid.uuid4().hex}.v1"
  monkeypatch.setattr(JobManager, "_handlers", {})

  class Input(pydantic.BaseModel):
    value: int = pydantic.Field(gt=0)

  class Double(
    JobHandler[Input],
    job_type=kind,
    description="Double a positive integer.",
    default_timeout_seconds=37,
  ):
    @classmethod
    async def can_handle(cls, parameters: Input) -> bool:
      return True

    @classmethod
    async def handle(cls, job: JobModel, parameters: Input) -> None:
      job.state = {"result": parameters.value * 2}

  await JobManager.sync_job_types()
  yield Double
  with TestSession.begin() as db:
    db.connection().execute(delete(JobModel).filter_by(type=kind))
    db.connection().execute(delete(JobTypeModel).filter_by(id=kind))


@pytest.mark.database
@pytest.mark.parametrize(("override", "expected"), [(None, 37), (45, 45)])
async def test_submission_with_only_a_persisted_catalog(double, override, expected):
  kind = double.type

  JobManager._handlers.clear()
  with pytest.raises(jsonschema.ValidationError):
    await JobManager.create(kind, {"value": 0})
  job = await JobManager.create(kind, {"value": 21}, override)
  assert job.id is not None and job.timeout_seconds == expected
  assert not await JobManager.run(job.id)

  class PreviousInput(pydantic.BaseModel):
    old_field: str

  class Previous(
    JobHandler[PreviousInput],
    job_type=kind,
    description="Old worker",
    default_timeout_seconds=37,
  ): ...

  # Its local model cannot invalidate a job accepted by another catalog version.
  assert not await JobManager.run(job.id)
  JobManager._handlers.clear()
  JobManager.register_handler(double)
  assert await JobManager.run(job.id)
  assert not await JobManager.run(job.id)
  result = await JobManager.get(job.id)
  assert result is not None and result.status == JobStatus.FINISHED
  assert result.state == {"result": 42}


@pytest.mark.database
@pytest.mark.parametrize("scheduled", [True, False])
async def test_shutdown_waits_for_the_job_only(double, monkeypatch, scheduled):
  from inkcre_core import Core, current_core
  from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID, logging_scope

  started, release = asyncio.Event(), asyncio.Event()

  async def handle(job, parameters):
    if scheduled:
      assert ENABLE_LOG_BACKEND.get() and TRACE_ID.get() == f"job.{job.id}"
    started.set()
    await asyncio.Event().wait()

  monkeypatch.setattr(double, "handle", handle)

  job = await JobManager.create(double.type, {"value": 1})
  assert job.id

  async def caller():
    assert await JobManager.run(job.id)
    await release.wait()

  task = None
  try:
    if scheduled:
      with logging_scope("poll", enable_backend=False):
        await JobManager.check()
        assert not ENABLE_LOG_BACKEND.get() and TRACE_ID.get() == "poll"
    else:
      task = asyncio.create_task(caller())
    await asyncio.wait_for(started.wait(), 2)
    await Core(current_core().engine).aclose()
    saved = await JobManager.get(job.id)
    assert saved and saved.status == JobStatus.RUNNING
    await asyncio.wait_for(JobManager.shutdown(), 2)
    saved = await JobManager.get(job.id)
    assert saved and saved.status == JobStatus.ABORTED
  finally:
    release.set()
    if task:
      await task


@pytest.mark.database
async def test_cancelled_waiter_does_not_strand_a_completed_job(double, monkeypatch):
  async def finish(job, parameters):
    job.state = {"result": parameters.value}
    asyncio.get_running_loop().call_soon(caller.cancel)

  monkeypatch.setattr(double, "handle", finish)
  job = await JobManager.create(double.type, {"value": 3})
  assert job.id
  caller = asyncio.create_task(JobManager.run(job.id))
  with pytest.raises(asyncio.CancelledError):
    await caller
  saved = await JobManager.get(job.id)
  assert saved and saved.status == JobStatus.FINISHED and saved.state == {"result": 3}


@pytest.mark.database
@pytest.mark.parametrize(
  "failure,status",
  [(TimeoutError(), JobStatus.TIMED_OUT), (ValueError(), JobStatus.FAILED)],
)
async def test_observer_failure_does_not_replace_job_outcome(
  double, monkeypatch, failure, status
):
  from inkcre_core.business.job import LOGGER
  from inkcre_core.libs.obsrv import telemetry
  from inkcre_core.libs.obsrv.propagation import PROPAGATOR
  from inkcre_core import current_core

  def broken(*args, **kwargs):
    raise RuntimeError("observer failed")

  async def fail(job, parameters):
    raise failure

  monkeypatch.setattr(double, "handle", fail)
  monkeypatch.setattr(current_core(), "telemetry", telemetry._Runtime())
  monkeypatch.setattr(PROPAGATOR, "inject", broken)
  monkeypatch.setattr(telemetry, "record_event", broken)
  monkeypatch.setattr(LOGGER.logger, "log", broken)
  job = await JobManager.create(double.type, {"value": 1})
  assert job.id and await JobManager.run(job.id)
  saved = await JobManager.get(job.id)
  assert saved and saved.status == status


@pytest.mark.parametrize(
  ("selection", "valid"),
  [
    ({"block": 42}, True),
    ({"references_of": 42}, True),
    ({"references_of": 42, "urls": ["https://example.org/read"]}, True),
    ({"references_of": 42, "urls": []}, False),
    ({"block": 42, "urls": ["https://example.org/read"]}, False),
    ({}, False),
    ({"block": 42, "references_of": 42}, False),
  ],
)
def test_summary_selection_is_enforced_even_without_local_handler(selection, valid):
  params = {"model": 1, **selection}
  profile = BUILTIN_JOB_TYPES_BY_ID[MATERIAL_SUMMARY.id]
  assert (
    jsonschema.Draft202012Validator(profile.parameters_schema).is_valid(params) is valid
  )
  if valid:
    assert (
      MATERIAL_SUMMARY.parameters_model.model_validate(params).model_dump(
        exclude_unset=True
      )
      == params
    )
  else:
    with pytest.raises(pydantic.ValidationError):
      MATERIAL_SUMMARY.parameters_model.model_validate(params)


@pytest.mark.database
async def test_source_commands_use_their_own_catalog_schema_without_a_plugin(
  application_core_scope,
):
  from inkcre_core.business.source import SourceBackfillJobHandler, SourceCollectJobHandler

  async with application_core_scope.sessions() as session:
    uow = JobUnitOfWork(JobRepository(session), SourceRepository(session))
    catalog = SourceTypesModel(
      id=f"test.{uuid.uuid4().hex}",
      description="Remote Source",
      collect_config_schema={"properties": {"limit": {"maximum": 10}}},
      backfill_config_schema={"properties": {"limit": {"minimum": 11}}},
    )
    session.add(catalog)
    await session.flush()
    source = SourceModel(type=catalog.id)
    await uow.sources.save(source)
    for handler, valid, invalid in (
      (SourceCollectJobHandler, 10, 11),
      (SourceBackfillJobHandler, 11, 10),
    ):
      params = {"source": source.id, "config": {"limit": valid}}
      assert await JobManager.normalize_parameters(handler.type, params, uow) == params
      params["config"] = {"limit": invalid}
      with pytest.raises(jsonschema.ValidationError) as error:
        await JobManager.normalize_parameters(handler.type, params, uow)
      assert list(error.value.absolute_path) == ["config", "limit"]
