"""Peer-authorized client operations on an existing DAV collection."""

from collections.abc import AsyncGenerator
import logging
from typing import Annotated, Literal

import aiohttp
from fastapi import (
  APIRouter,
  BackgroundTasks,
  Depends,
  Header,
  HTTPException,
  Query,
  Request,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from inkcre_core.business.info_base.storage.dav import WebDAVError, strong_etag
from inkcre_core.business.job import JobManager
from inkcre_core.business.source import SourceManager

from .protocol import Resource, WebDAVClient, WebDAVRequestError
from .schema import WebDAVSourceConfig
from .source import Source, schedule_refresh

api = APIRouter(prefix="/sources/{source_id}")
Path = Annotated[str, Query(min_length=1)]


async def _client(source_id: int) -> AsyncGenerator[WebDAVClient, None]:
  source = await SourceManager.get(source_id)
  if not source or SourceManager.source_class(source.type) is not Source:
    raise HTTPException(404, "WebDAV Source not found")
  try:
    async with WebDAVClient(WebDAVSourceConfig.model_validate(source.config)) as client:
      yield client
  except WebDAVRequestError as error:
    code = error.status if 400 <= error.status < 500 else 502
    raise HTTPException(code, str(error)) from None
  except WebDAVError as error:
    raise HTTPException(502, str(error)) from None


Client = Annotated[WebDAVClient, Depends(_client)]


def _validate(client: WebDAVClient, path: str, *, directory: bool | None = None) -> None:
  if directory is not None and path.endswith("/") != directory:
    raise HTTPException(422, "Only directory paths end in /")
  try:
    client.url(path)
  except WebDAVError as error:
    raise HTTPException(422, str(error)) from None


def _condition(etag: str, *, directory: bool = False) -> dict[str, str]:
  # Some servers return ETags in directory listings but reject them in If-Match.
  # Only the caller can opt into an existence check. Never retry a stale write.
  if directory and etag == "*":
    return {"If-Match": "*"}
  if not strong_etag(etag):
    raise HTTPException(422, "Use one strong ETag from the directory listing")
  return {"If-Match": etag}


class Change(BaseModel):
  applied: bool = True
  refresh_job: int | None
  warning: str | None = None


async def _changed(
  source_id: int,
  client: WebDAVClient,
  background: BackgroundTasks,
  move: tuple[str, str] | None = None,
) -> Change:
  try:
    job = await schedule_refresh(source_id, client.config, move)
  except Exception as error:
    # Never report a confirmed remote write as failed or encourage a replay.
    logging.getLogger(__name__).error(
      "WebDAV refresh admission failed",
      extra={"source_id": source_id, "error.type": type(error).__name__},
    )
    return Change(
      refresh_job=None,
      warning="Remote change succeeded. Run Source collect to refresh references.",
    )
  background.add_task(JobManager.notify_worker)
  return Change(refresh_job=job)


@api.get("/entries")
async def entries(client: Client, path: str = "") -> list[Resource]:
  if path:
    _validate(client, path, directory=True)
  return await client.list_directory(path)


async def _download(
  client: Client, path: Path, if_match: Annotated[str | None, Header()] = None
) -> AsyncGenerator[aiohttp.ClientResponse, None]:
  _validate(client, path, directory=False)
  async with client.request(
    "GET", path, headers=_condition(if_match) if if_match else {}
  ) as response:
    yield response


@api.get("/file")
async def download(
  remote: Annotated[aiohttp.ClientResponse, Depends(_download)],
) -> StreamingResponse:
  """Stream bytes without materializing a second object in the information base."""
  headers = {"Content-Disposition": "attachment", "Cache-Control": "no-store"}
  for key in ("ETag", "Content-Length"):
    if key in remote.headers:
      headers[key] = remote.headers[key]
  return StreamingResponse(
    remote.content.iter_chunked(65536),
    headers=headers,
    media_type="application/octet-stream",
  )


@api.put("/file")
async def upload(  # noqa: PLR0913 - FastAPI request, header and job notification
  source_id: int,
  client: Client,
  path: Path,
  request: Request,
  background: BackgroundTasks,
  if_match: Annotated[str | None, Header()] = None,
) -> Change:
  _validate(client, path, directory=False)
  headers = _condition(if_match) if if_match is not None else {"If-None-Match": "*"}
  if length := request.headers.get("Content-Length"):
    headers["Content-Length"] = length
  async with client.request("PUT", path, headers=headers, data=request.stream()):
    pass
  return await _changed(source_id, client, background)


@api.post("/directory")
async def mkdir(
  source_id: int, client: Client, path: Path, background: BackgroundTasks
) -> Change:
  _validate(client, path, directory=True)
  async with client.request("MKCOL", path, headers={"If-None-Match": "*"}):
    pass
  return await _changed(source_id, client, background)


class Transfer(BaseModel):
  model_config = ConfigDict(extra="forbid")
  operation: Literal["move", "copy"]
  path: str = Field(min_length=1)
  destination: str = Field(min_length=1)
  etag: str


@api.post("/transfer")
async def transfer(
  source_id: int, client: Client, body: Transfer, background: BackgroundTasks
) -> Change:
  _validate(client, body.path)
  _validate(client, body.destination, directory=body.path.endswith("/"))
  if body.path == body.destination or (
    body.path.endswith("/") and body.destination.startswith(body.path)
  ):
    raise HTTPException(422, "Destination must be outside the original resource")
  headers = {
    **_condition(body.etag, directory=body.path.endswith("/")),
    "Destination": str(client.url(body.destination)),
    "Overwrite": "F",
  }
  async with client.request(body.operation.upper(), body.path, headers=headers):
    pass
  move = (body.path, body.destination) if body.operation == "move" else None
  return await _changed(source_id, client, background, move)


@api.delete("/entry")
async def delete(
  source_id: int,
  client: Client,
  path: Path,
  background: BackgroundTasks,
  if_match: Annotated[str, Header()],
) -> Change:
  """Delete the selected resource. Directory deletion includes descendants."""
  _validate(client, path)
  headers = _condition(if_match, directory=path.endswith("/"))
  async with client.request("DELETE", path, headers=headers):
    pass
  return await _changed(source_id, client, background)
