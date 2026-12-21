import uuid

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import pytest
from sqlalchemy import column
from sqlmodel import col, select

from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.database_contract.jobs import BUILTINS, MATERIAL_SUMMARY
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.persistence.source.repository import SourceRepository
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.schemas.source import SourceModel, SourceTypesModel
from tests.database import TestSession


def test_serving_peer_binds_every_builtin_to_its_catalog_model():
  import run

  assert len(BUILTINS) == len(BUILTIN_JOB_TYPES_BY_ID)
  for spec in BUILTINS:
    handler = run.JobManager._handlers[spec.id]
    profile = BUILTIN_JOB_TYPES_BY_ID[spec.id]
    assert handler.parameters_model is spec.parameters_model
    assert handler.parameters_model.model_json_schema() == profile.parameters_schema
    assert handler.description == profile.description
    assert handler.default_timeout_seconds == profile.default_timeout_seconds


@pytest.mark.database
def test_catalog_sync_only_rewrites_changed_rows(async_runner, application_core_scope):
  async def scenario():
    async with application_core_scope.sessions() as session:
      jobs = JobRepository(session)
      rows = [
        dict(
          id=f"test.{uuid.uuid4().hex}",
          description="Test",
          parameters_schema={"type": "object", "properties": {}},
          default_timeout_seconds=37,
        )
        for _ in range(2)
      ]
      # PostgreSQL assigns a new ctid even to an UPDATE with identical values.
      versions = (
        select(column("ctid"))
        .select_from(JobTypeModel)
        .where(col(JobTypeModel.id).in_([row["id"] for row in rows]))
        .order_by(col(JobTypeModel.id))
      )
      await jobs.sync_types(rows)
      before = (await session.scalars(versions)).all()
      await jobs.sync_types(
        [{**row, "parameters_schema": {"properties": {}, "type": "object"}} for row in rows]
      )
      assert (await session.scalars(versions)).all() == before
      await jobs.sync_types([rows[0], {**rows[1], "default_timeout_seconds": 45}])
      assert len(set(before) & set(await session.scalars(versions))) == 1
      changed = await jobs.get_type(rows[1]["id"])
      assert changed is not None and changed.default_timeout_seconds == 45

  async_runner.run(scenario())


@pytest.mark.database
@pytest.mark.usefixtures("job_execution")
@pytest.mark.parametrize(("override", "expected"), [(None, 37), (45, 45)])
def test_custom_job_submission_with_only_a_persisted_catalog(
  async_runner, monkeypatch, sql_reads, override, expected
):
  kind = f"test.{uuid.uuid4().hex}.v1"
  monkeypatch.setattr(JobManager, "_handlers", {})

  class Input(pydantic.BaseModel):
    value: int = pydantic.Field(gt=0)

  class Double(
    JobHandler[Input],
    job_type=kind,
    parameters_model=Input,
    description="Double a positive integer.",
    default_timeout_seconds=37,
  ):
    @classmethod
    async def can_handle(cls, parameters: Input) -> bool:
      return True

    @classmethod
    async def handle(cls, job: JobModel, parameters: Input) -> None:
      job.state = {"result": parameters.value * 2}

  async def scenario():
    await JobManager.sync_job_types()
    profile = await JobManager.get_type(kind)
    assert profile is not None and profile.parameters_schema == Input.model_json_schema()
    JobManager._handlers.clear()
    sql_reads.clear()
    job = await JobManager.create(kind, {"value": 21}, override)
    assert sum("job_types" in sql for sql in sql_reads) == 1
    assert job.id is not None and job.timeout_seconds == expected
    assert not await JobManager.run(job.id)

    JobManager.register_handler(Double)
    assert await JobManager.run(job.id)
    assert not await JobManager.run(job.id)
    result = await JobManager.get(job.id)
    assert result is not None and result.status == JobStatus.FINISHED
    assert result.state == {"result": 42}

  try:
    async_runner.run(scenario())
  finally:
    with TestSession() as db:
      for row in db.exec(select(JobModel).filter_by(type=kind)):
        db.delete(row)
      db.flush()
      profile = db.get(JobTypeModel, kind)
      if profile is not None:
        db.delete(profile)
      db.commit()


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
def test_source_commands_use_their_own_catalog_schema_without_a_plugin(
  async_runner, application_core_scope
):
  from inkcre_core.business.source import SourceBackfillJobHandler, SourceCollectJobHandler

  async def scenario():
    async with application_core_scope.sessions() as session:
      uow = JobUnitOfWork(JobRepository(session), SourceRepository(session))
      catalog = SourceTypesModel(
        id=f"test.{uuid.uuid4().hex}",
        description="Remote Source",
        config_schema={},
        collect_config_schema={"properties": {"limit": {"maximum": 10}}},
        backfill_config_schema={"properties": {"limit": {"minimum": 11}}},
      )
      session.add(catalog)
      await session.flush()
      source = SourceModel(type=catalog.id, config={})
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

  async_runner.run(scenario())
