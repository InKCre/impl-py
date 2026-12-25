import typing

import fastapi
from fastapi.responses import JSONResponse
import pydantic

from app.business.extension import (
  EXTENSION_HOST,
  EXTENSION_MANAGEMENT_CAPABILITY,
  ExtensionDelegationError,
  InstalledExtension,
)
from app.business.extension.errors import ExtensionHostError
from inkcre_core.utils.pagination import name_page
from inkcre_core.business.peer import (
  CapabilityDelegationUnavailable,
  PeerHTTPInbound,
  PeerManager,
  PeerProtocolError,
)
from inkcre_core.schemas.extension import (
  DisableExtensionCommand,
  EnableExtensionCommand,
  ExtensionManagementCommand,
  ExtensionPeerStatus,
  ExtensionStatusCommand,
  SelectExtensionCommand,
  SelectExtensionInput,
  UnselectExtensionCommand,
)
from inkcre_core.schemas.peer import PeerRef

from .validation import request_input


ROUTER = fastapi.APIRouter(tags=["extension"])
PEER_INBOUND = PeerHTTPInbound(
  capability=EXTENSION_MANAGEMENT_CAPABILITY,
  method="POST",
  path="/extension-management/v2",
)


def _coordinate(namespace: str, name: str) -> str:
  return f"{namespace}/{name}"


def _raise_http_error(error: ExtensionHostError) -> typing.NoReturn:
  if isinstance(error, pydantic.ValidationError):
    status_code = fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT
  elif "not installed" in str(error) or "no selection" in str(error):
    status_code = fastapi.status.HTTP_404_NOT_FOUND
  else:
    status_code = fastapi.status.HTTP_409_CONFLICT
  raise fastapi.HTTPException(status_code=status_code, detail=str(error)) from error


async def _manage_extension(
  command: ExtensionManagementCommand, route_to_peer: PeerRef | None
) -> ExtensionPeerStatus:
  target = route_to_peer or PeerManager.get_current_peer_ref()
  try:
    return await EXTENSION_HOST.manage(command, route_to_peer=target)
  except CapabilityDelegationUnavailable as error:
    raise fastapi.HTTPException(
      status_code=fastapi.status.HTTP_503_SERVICE_UNAVAILABLE,
      detail=f"Peer {target} is unavailable for extension management",
    ) from error
  except PeerProtocolError as error:
    raise fastapi.HTTPException(
      status_code=fastapi.status.HTTP_502_BAD_GATEWAY,
      detail=f"Could not confirm the extension management result on Peer {target}",
    ) from error
  except ExtensionDelegationError as error:
    raise fastapi.HTTPException(
      status_code=error.status_code or fastapi.status.HTTP_502_BAD_GATEWAY,
      detail=error.detail,
      headers={"Retry-After": error.retry_after} if error.retry_after is not None else None,
    ) from error
  except ExtensionHostError as error:
    _raise_http_error(error)


@ROUTER.get("/extensions")
async def list_extensions(
  limit: int | None = fastapi.Query(None, gt=0), cursor: str | None = None
) -> dict[str, typing.Any]:
  rows, after = name_page(await EXTENSION_HOST.list(), limit, cursor, lambda row: row.name)
  return {"extensions": rows, "next_cursor": after}


@ROUTER.get("/extensions/{namespace}/{name}")
async def get_extension(namespace: str, name: str) -> InstalledExtension:
  try:
    return await EXTENSION_HOST.get(_coordinate(namespace, name))
  except ExtensionHostError as error:
    _raise_http_error(error)


@ROUTER.post("/extensions/{namespace}/{name}/selection")
async def select_extension(
  namespace: str,
  name: str,
  body: SelectExtensionInput,
  route_to_peer: PeerRef | None = None,
) -> ExtensionPeerStatus:
  source = (
    {"source_repository": body.source_repository}
    if "source_repository" in body.model_fields_set
    else {}
  )
  return await _manage_extension(
    SelectExtensionCommand(
      action="select",
      extension=_coordinate(namespace, name),
      distribution=body.distribution,
      version=body.version,
      **source,
    ),
    route_to_peer,
  )


@ROUTER.get("/extensions/{namespace}/{name}/status")
async def extension_status(
  namespace: str, name: str, route_to_peer: PeerRef | None = None
) -> ExtensionPeerStatus:
  return await _manage_extension(
    ExtensionStatusCommand(action="status", extension=_coordinate(namespace, name)),
    route_to_peer,
  )


@ROUTER.delete("/extensions/{namespace}/{name}/selection")
async def unselect_extension(
  namespace: str, name: str, route_to_peer: PeerRef | None = None
) -> ExtensionPeerStatus:
  return await _manage_extension(
    UnselectExtensionCommand(action="unselect", extension=_coordinate(namespace, name)),
    route_to_peer,
  )


@ROUTER.put("/extensions/{namespace}/{name}/config")
async def update_extension_config(
  namespace: str,
  name: str,
  body: dict[str, typing.Any] = fastapi.Body(...),
) -> InstalledExtension:
  try:
    with request_input():
      return await EXTENSION_HOST.update_config(
        _coordinate(namespace, name),
        body,
        peer_id=PeerManager.get_current_peer_ref(),
      )
  except ExtensionHostError as error:
    _raise_http_error(error)


@ROUTER.patch("/extensions/{namespace}/{name}/config")
async def patch_extension_config(
  namespace: str, name: str, body: dict[str, typing.Any] = fastapi.Body(...)
) -> InstalledExtension:
  try:
    with request_input():
      return await EXTENSION_HOST.patch_config(
        _coordinate(namespace, name),
        body,
        peer_id=PeerManager.get_current_peer_ref(),
      )
  except ExtensionHostError as error:
    _raise_http_error(error)


@ROUTER.post("/extensions/{namespace}/{name}/enable")
async def enable_extension(
  namespace: str, name: str, route_to_peer: PeerRef | None = None
) -> ExtensionPeerStatus:
  return await _manage_extension(
    EnableExtensionCommand(action="enable", extension=_coordinate(namespace, name)),
    route_to_peer,
  )


@ROUTER.post("/extensions/{namespace}/{name}/disable")
async def disable_extension(
  namespace: str, name: str, route_to_peer: PeerRef | None = None
) -> ExtensionPeerStatus:
  return await _manage_extension(
    DisableExtensionCommand(action="disable", extension=_coordinate(namespace, name)),
    route_to_peer,
  )


@ROUTER.post(
  "/extension-management/v2", include_in_schema=False, response_model=ExtensionPeerStatus
)
async def manage_extension_v2(
  request: fastapi.Request, body: ExtensionManagementCommand
) -> ExtensionPeerStatus | JSONResponse:
  startup = getattr(request.state, "extension_startup", None)
  if startup is not None:
    content: dict[str, typing.Any] = {"detail": "Peer runtime is not ready"}
    if isinstance(body, ExtensionStatusCommand):
      status = await EXTENSION_HOST.status(
        PeerManager.get_current_peer_ref(), body.extension, startup=True
      )
      content.update(status.model_dump(mode="json"), runtime=startup)
    return JSONResponse(status_code=503, headers={"Retry-After": "3"}, content=content)
  try:
    return await EXTENSION_HOST.manage_local(body)
  except ExtensionHostError as error:
    _raise_http_error(error)


@ROUTER.post("/extension-management", include_in_schema=False, response_model=None)
async def reject_legacy_extension_management() -> typing.NoReturn:
  raise fastapi.HTTPException(
    status_code=fastapi.status.HTTP_410_GONE,
    detail="Extension management v1 is retired; use core.extension.management.v2",
  )
