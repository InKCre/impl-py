from collections.abc import Callable
import typing

import fastapi

from inkcre_core.business.job import JobManager, UnknownJobTypeError
from inkcre_core.business.source.main import (
  SourceNotFoundError,
  UnsupportedSourceCommandError,
)
from app.business.sink import SinkError, SinkNotFoundError
from inkcre_core.schemas.job import JobCreateForm, JobModel, JobStatus, JobTypeModel

from .validation import PageLimit, found, http_error, page, request_input


ROUTER = fastapi.APIRouter(tags=["job"])


async def _job_receipt(
  request: fastapi.Request, response: fastapi.Response, background: fastapi.BackgroundTasks
) -> Callable[[JobModel], JobModel]:
  def created(job: JobModel) -> JobModel:
    response.headers["Location"] = str(request.url_for("get_job", job_id=job.id))
    background.add_task(JobManager.notify_worker)
    return job

  return created


JobReceipt = typing.Annotated[Callable[[JobModel], JobModel], fastapi.Depends(_job_receipt)]


@ROUTER.get("/job-types")
async def list_job_types(
  limit: PageLimit = None, cursor: str | None = None
) -> dict[str, object]:
  return page("job_types", await JobManager.list_types(limit=limit, cursor=cursor))


@ROUTER.get("/job-types/{type_}")
async def get_job_type(type_: str) -> JobTypeModel:
  return found(await JobManager.get_type(type_), f"Job type {type_!r} not found")


@ROUTER.get("/jobs")
async def list_jobs(
  limit: int = fastapi.Query(20, gt=0),
  cursor: int | None = None,
  type_: str | None = fastapi.Query(None, alias="type"),
  status: JobStatus | None = None,
) -> dict[str, object]:
  return page(
    "jobs",
    await JobManager.list_jobs(limit=limit, cursor=cursor, type_=type_, status=status),
  )


@ROUTER.get("/jobs/{job_id}")
async def get_job(job_id: int) -> JobModel:
  return found(await JobManager.get(job_id), f"Job {job_id} not found")


@ROUTER.post("/jobs", status_code=201)
async def create_job(body: JobCreateForm, created: JobReceipt) -> JobModel:
  with (
    http_error(422, UnknownJobTypeError, UnsupportedSourceCommandError, SinkError),
    http_error(404, SourceNotFoundError, SinkNotFoundError),
    request_input("parameters"),
  ):
    job = await JobManager.create(body.type, body.parameters, body.timeout_seconds)
  return created(job)


@ROUTER.post("/jobs/{job_id}/abort")
async def abort_job(job_id: int) -> JobModel:
  return found(await JobManager.abort(job_id), f"Job {job_id} not found")
