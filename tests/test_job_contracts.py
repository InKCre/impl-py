import uuid

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import pytest
from sqlmodel import select

from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.database_contract.jobs import BUILTINS, MATERIAL_SUMMARY
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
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
def test_custom_job_submission_with_only_a_persisted_catalog(
  async_runner, job_execution, monkeypatch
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
    job = await JobManager.create(kind, {"value": 21})
    assert job.id is not None and job.timeout_seconds == 37
    assert not await JobManager.run(job.id)

    JobManager.register_handler(Double)
    from sqlalchemy import text

    with TestSession() as guard:
      guard.connection().execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('inkcre.job.admission', 0))")
      )
      assert not await JobManager.run(job.id)
      pending = await JobManager.get(job.id)
      assert pending is not None and pending.status == JobStatus.PENDING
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
