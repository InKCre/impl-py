import contextlib

import fastapi

from inkcre_core.business.cron import (
  CronManager,
  CronNotFoundError,
  InvalidCronScheduleError,
)
from inkcre_core.business.job import UnknownJobTypeError
from inkcre_core.business.source.main import (
  SourceNotFoundError,
  UnsupportedSourceCommandError,
)
from inkcre_core.schemas.cron import CronForm, CronModel, CronUpdateForm
from inkcre_core.schemas.job import JobModel

from .job import JobReceipt
from .validation import PageLimit, deleted, found, http_error, page, request_input


ROUTER = fastapi.APIRouter(prefix="/crons", tags=["cron"])


@contextlib.contextmanager
def _template_input():
  with (
    http_error(404, CronNotFoundError, SourceNotFoundError),
    http_error(
      422, InvalidCronScheduleError, UnknownJobTypeError, UnsupportedSourceCommandError
    ),
    request_input(),
  ):
    yield


@ROUTER.get("")
async def list_crons(
  limit: PageLimit = None, cursor: int | None = None
) -> dict[str, object]:
  return page("crons", await CronManager.list_crons(limit=limit, cursor=cursor))


@ROUTER.get("/{cron_id}")
async def get_cron(cron_id: int) -> CronModel:
  return found(await CronManager.get(cron_id), f"Cron {cron_id} not found")


@ROUTER.post("", status_code=201)
async def create_cron(
  body: CronForm, request: fastapi.Request, response: fastapi.Response
) -> CronModel:
  with _template_input():
    result = await CronManager.create(body)
  response.headers["Location"] = str(request.url_for("get_cron", cron_id=result.id))
  return result


@ROUTER.patch("/{cron_id}")
async def update_cron(cron_id: int, body: CronUpdateForm) -> CronModel:
  with _template_input():
    return await CronManager.patch(cron_id, body)


@ROUTER.delete("/{cron_id}", status_code=204)
async def delete_cron(cron_id: int) -> None:
  deleted(await CronManager.delete(cron_id), f"Cron {cron_id} not found")


@ROUTER.post("/{cron_id}/run", status_code=201)
async def run_cron(cron_id: int, created: JobReceipt) -> JobModel:
  with _template_input():
    job = await CronManager.run_now(cron_id)
  return created(job)
