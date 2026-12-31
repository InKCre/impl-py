from contextlib import contextmanager

import fastapi

from app.business import inventory

from inkcre_core.business.peer import PeerManager
from app.business.sink import (
  SinkError,
  SinkManager,
  SinkNotFoundError,
  SinkStateConflictError,
  UnknownSinkTypeError,
)
from inkcre_core.schemas.sink import SinkCreateForm, SinkID, SinkModel, SinkTypeModel

from .validation import ConfigRoute, found, request_input


ROUTER = fastapi.APIRouter(route_class=ConfigRoute, tags=["sink"])
_SINK_ERRORS = {
  SinkNotFoundError: 404,
  UnknownSinkTypeError: 422,
  SinkStateConflictError: 409,
}


@contextmanager
def _sink_errors():
  try:
    yield
  except SinkError as error:
    code = next(
      (code for kind, code in _SINK_ERRORS.items() if isinstance(error, kind)), 500
    )
    raise fastapi.HTTPException(code, str(error)) from error


@ROUTER.get("/sink-types")
async def list_sink_types() -> tuple[SinkTypeModel, ...]:
  return await SinkManager.list_types()


@ROUTER.get("/sink-types/{type_}")
async def get_sink_type(type_: str) -> SinkTypeModel:
  return found(await SinkManager.get_type(type_), f"Sink type {type_!r} not found")


@ROUTER.get("/sinks")
async def list_sinks() -> list[inventory.SinkInfo]:
  rows, _ = await inventory.sinks()
  return rows


@ROUTER.post("/sinks", status_code=201, response_model=inventory.SinkInfo)
async def create_sink(body: SinkCreateForm) -> SinkModel:
  with _sink_errors(), request_input("config"):
    return await SinkManager.create(body.type, nickname=body.nickname, config=body.config)


@ROUTER.get("/sinks/{sink_id}")
async def get_sink(sink_id: SinkID) -> SinkModel:
  with _sink_errors():
    return await SinkManager.get(sink_id)


@ROUTER.put("/sinks/{sink_id}/config", response_model=inventory.SinkInfo)
async def update_sink_config(
  sink_id: SinkID,
  body: dict[str, object] = fastapi.Body(...),
) -> SinkModel:
  with _sink_errors(), request_input():
    return await SinkManager.update_config(sink_id, body)


@ROUTER.post("/sinks/{sink_id}/enable", response_model=inventory.SinkInfo)
async def enable_sink(sink_id: SinkID) -> SinkModel:
  with _sink_errors():
    return await SinkManager.enable(sink_id, PeerManager.get_current_peer_ref())


@ROUTER.post("/sinks/{sink_id}/disable", response_model=inventory.SinkInfo)
async def disable_sink(sink_id: SinkID) -> SinkModel:
  with _sink_errors():
    return await SinkManager.disable(sink_id, PeerManager.get_current_peer_ref())


@ROUTER.delete("/sinks/{sink_id}", status_code=204)
async def delete_sink(sink_id: SinkID) -> fastapi.Response:
  with _sink_errors():
    await SinkManager.delete(sink_id)
  return fastapi.Response(status_code=fastapi.status.HTTP_204_NO_CONTENT)
