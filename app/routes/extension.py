from collections.abc import Generator
from contextlib import contextmanager
import typing

import fastapi

from app.business import inventory
from fastapi.responses import JSONResponse

from app.business.extension import (
  EXTENSION_HOST,
  ExtensionDelegationError,
  InstalledExtension,
)
from app.business.extension.errors import ExtensionHostError, ExtensionNotInstalledError
from app.business.peer.routes import peer_capability
from inkcre_core.business.peer import PeerManager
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

from .peer import peer_errors
from .validation import ConfigRoute, PageLimit, page, request_input


ROUTER = fastapi.APIRouter(route_class=ConfigRoute, tags=["extension"])
MANAGEMENT_PATH = "/extension-management/v2"


def _coordinate(namespace: str, name: str) -> str:
  return f"{namespace}/{name}"


@contextmanager
def _host_errors() -> Generator[None]:
  try:
    yield
  except ExtensionDelegationError as error:
    raise fastapi.HTTPException(
      error.status_code or 502,
      error.detail,
      headers={"Retry-After": error.retry_after} if error.retry_after is not None else None,
    ) from error
  except ExtensionHostError as error:
    status = 404 if isinstance(error, ExtensionNotInstalledError) else 409
    raise fastapi.HTTPException(status, str(error)) from error


async def _manage_extension(
  command: ExtensionManagementCommand, route_to_peer: PeerRef | None
) -> ExtensionPeerStatus:
  target = route_to_peer or PeerManager.get_current_peer_ref()
  with peer_errors(EXTENSION_HOST.peer_call, target), _host_errors():
    return await EXTENSION_HOST.manage(command, route_to_peer=target)


@ROUTER.get("/extensions")
async def list_extensions(
  limit: PageLimit = None, cursor: str | None = None
) -> dict[str, object]:
  return page("extensions", await inventory.extensions(limit, cursor))


@ROUTER.get("/extensions/{namespace}/{name}")
async def get_extension(namespace: str, name: str) -> InstalledExtension:
  with _host_errors():
    return await EXTENSION_HOST.get(_coordinate(namespace, name))


@ROUTER.post("/extensions/{namespace}/{name}/selection")
async def select_extension(
  namespace: str,
  name: str,
  body: SelectExtensionInput,
  route_to_peer: PeerRef | None = None,
) -> ExtensionPeerStatus:
  return await _manage_extension(
    SelectExtensionCommand(
      action="select",
      extension=_coordinate(namespace, name),
      **body.model_dump(exclude_unset=True),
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


@ROUTER.put("/extensions/{namespace}/{name}/config", response_model=inventory.ExtensionInfo)
async def update_extension_config(
  namespace: str,
  name: str,
  body: dict[str, object] = fastapi.Body(...),
) -> InstalledExtension:
  with _host_errors(), request_input():
    return await EXTENSION_HOST.update_config(
      _coordinate(namespace, name),
      body,
      peer_id=PeerManager.get_current_peer_ref(),
    )


@ROUTER.patch(
  "/extensions/{namespace}/{name}/config", response_model=inventory.ExtensionInfo
)
async def patch_extension_config(
  namespace: str, name: str, body: dict[str, object] = fastapi.Body(...)
) -> InstalledExtension:
  with _host_errors(), request_input():
    return await EXTENSION_HOST.patch_config(
      _coordinate(namespace, name),
      body,
      peer_id=PeerManager.get_current_peer_ref(),
    )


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


@ROUTER.post(MANAGEMENT_PATH, include_in_schema=False, response_model=ExtensionPeerStatus)
@peer_capability(EXTENSION_HOST.peer_call.capability)
async def manage_extension_v2(
  request: fastapi.Request, body: ExtensionManagementCommand
) -> ExtensionPeerStatus | JSONResponse:
  startup = getattr(request.state, "extension_startup", None)
  if startup is not None:
    content: dict[str, object] = {"detail": "Peer runtime is not ready"}
    if isinstance(body, ExtensionStatusCommand):
      status = await EXTENSION_HOST.status(
        PeerManager.get_current_peer_ref(), body.extension, startup=True
      )
      content.update(status.model_dump(mode="json"), runtime=startup)
    return JSONResponse(status_code=503, headers={"Retry-After": "3"}, content=content)
  return await _manage_extension(body, None)


@ROUTER.post("/extension-management", include_in_schema=False, response_model=None)
async def reject_legacy_extension_management() -> typing.NoReturn:
  raise fastapi.HTTPException(
    status_code=fastapi.status.HTTP_410_GONE,
    detail="Extension management v1 is retired; use core.extension.management.v2",
  )
