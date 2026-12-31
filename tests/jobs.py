"""Run a real Job and check the result committed for other database readers."""

from inkcre_core.business.job import JobManager
from inkcre_core.schemas.job import JobModel, JobStatus
from tests.database import TestSession, required_id


async def run_job(
  job: JobModel | int, expected: JobStatus = JobStatus.FINISHED
) -> JobModel:
  identity = job if isinstance(job, int) else required_id(job.id)
  assert await JobManager.run(identity)
  with TestSession() as db:
    stored = db.get_one(JobModel, identity)
  assert stored.status is expected, (identity, stored.status)
  return stored


async def execute_job(
  job_type: str, parameters: dict, *, expected: JobStatus = JobStatus.FINISHED
) -> JobModel:
  return await run_job(await JobManager.create(job_type, parameters), expected)


async def run_source_job(
  job_type: str,
  source_id: int,
  config: dict | None = None,
  *,
  expected: JobStatus = JobStatus.FINISHED,
) -> JobModel:
  return await execute_job(
    job_type, {"source": source_id, "config": config or {}}, expected=expected
  )
