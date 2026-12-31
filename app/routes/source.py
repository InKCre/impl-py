import fastapi

from app.business import inventory

from inkcre_core.business.job import JobManager
from inkcre_core.business.source import SOURCE_BACKFILL_JOB_TYPE, SOURCE_COLLECT_JOB_TYPE
from inkcre_core.business.source.main import (
  SourceManager,
  SourceNotFoundError,
  UnsupportedSourceCommandError,
)
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import (
  SourceCreateForm,
  SourceModel,
  SourceTypesModel,
  SourceUpdateForm,
)

from .job import JobReceipt
from .validation import (
  ConfigRoute,
  PageLimit,
  database_write,
  deleted,
  found,
  http_error,
  page,
  request_input,
)


ROUTER = fastapi.APIRouter(route_class=ConfigRoute, tags=["source"])


@ROUTER.get("/source-types")
async def list_source_types(
  limit: PageLimit = None, cursor: str | None = None
) -> dict[str, object]:
  return page("source_types", await SourceManager.list_types(limit=limit, cursor=cursor))


@ROUTER.get("/source-types/{type_}")
async def get_source_type(type_: str) -> SourceTypesModel:
  return found(await SourceManager.get_type(type_), f"Source type {type_!r} not found")


@ROUTER.get("/sources")
async def list_sources(
  limit: PageLimit = None, cursor: int | None = None
) -> dict[str, object]:
  return page("sources", await inventory.sources(limit=limit, cursor=cursor))


@ROUTER.get("/sources/{source_id}")
async def get_source(source_id: int) -> SourceModel:
  return found(await SourceManager.get(source_id), f"Source {source_id} not found")


@ROUTER.post("/sources", status_code=201, response_model=inventory.SourceInfo)
async def create_source(
  body: SourceCreateForm, request: fastapi.Request, response: fastapi.Response
) -> SourceModel:
  with http_error(404, SourceNotFoundError), database_write(), request_input():
    source = await SourceManager.create(body.type, body.nickname, body.config, body.storage)
  response.headers["Location"] = str(request.url_for("get_source", source_id=source.id))
  return source


@ROUTER.patch("/sources/{source_id}", response_model=inventory.SourceInfo)
async def update_source(source_id: int, body: SourceUpdateForm) -> SourceModel:
  with http_error(404, SourceNotFoundError), database_write(), request_input():
    return await SourceManager.update(source_id, body)


@ROUTER.delete("/sources/{source_id}", status_code=204)
async def delete_source(source_id: int) -> None:
  deleted(await SourceManager.delete(source_id), f"Source {source_id} not found")


async def _collect_job(
  source_id: int, type_: str, config: dict, timeout: int | None
) -> JobModel:
  with (
    http_error(404, SourceNotFoundError),
    http_error(422, UnsupportedSourceCommandError),
    request_input(strip=("config",)),
  ):
    return await JobManager.create(type_, {"source": source_id, "config": config}, timeout)


@ROUTER.post("/sources/{source_id}/collect", status_code=201)
async def run_source_collect(
  source_id: int,
  created: JobReceipt,
  body: dict = fastapi.Body(default_factory=dict),
  timeout_seconds: int | None = fastapi.Query(None, gt=0),
) -> JobModel:
  return created(
    await _collect_job(source_id, SOURCE_COLLECT_JOB_TYPE, body, timeout_seconds)
  )


@ROUTER.post("/sources/{source_id}/backfill", status_code=201)
async def run_source_backfill(
  source_id: int,
  body: dict,
  created: JobReceipt,
  timeout_seconds: int | None = fastapi.Query(None, gt=0),
) -> JobModel:
  return created(
    await _collect_job(source_id, SOURCE_BACKFILL_JOB_TYPE, body, timeout_seconds)
  )
