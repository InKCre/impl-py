from collections.abc import Generator
from contextlib import contextmanager
import typing

import fastapi

from app.business.extension import (
  EXTENSION_HOST,
  ExtensionDelegationError,
  InstalledExtension,
)
from app.business.extension.errors import ExtensionHostError, ExtensionNotInstalledError
from inkcre_core.utils.pagination import name_page
from inkcre_core.business.peer import PeerHTTPInbound, PeerManager
from inkcre_core.schemas.extension import (
  DisableExtensionCommand,
  EnableExtensionCommand,
  ExtensionManagementCommand,
  ExtensionPeerStatus,
  SelectExtensionCommand,
  SelectExtensionInput,
  UnselectExtensionCommand,
)
from inkcre_core.schemas.peer import PeerRef

from .peer import peer_errors
from .validation import request_input


ROUTER = fastapi.APIRouter(tags=["extension"])
PEER_INBOUND = PeerHTTPInbound(
  capability=EXTENSION_HOST.peer_call.capability,
  method="POST",
  path="/extension-management/v2",
)


def _coordinate(namespace: str, name: str) -> str:
  return f"{namespace}/{name}"


@contextmanager
def _host_errors() -> Generator[None]:
  try:
    yield
  except ExtensionDelegationError as error:
    raise fastapi.HTTPException(error.status_code or 502, error.detail) from error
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
  limit: int | None = fastapi.Query(None, gt=0), cursor: str | None = None
) -> dict[str, typing.Any]:
  rows, after = name_page(await EXTENSION_HOST.list(), limit, cursor, lambda row: row.name)
  return {"extensions": rows, "next_cursor": after}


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
  with _host_errors(), request_input():
    return await EXTENSION_HOST.update_config(
      _coordinate(namespace, name),
      body,
      peer_id=PeerManager.get_current_peer_ref(),
    )


@ROUTER.patch("/extensions/{namespace}/{name}/config")
async def patch_extension_config(
  namespace: str, name: str, body: dict[str, typing.Any] = fastapi.Body(...)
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


@ROUTER.post(PEER_INBOUND.path, include_in_schema=False)
async def manage_extension_v2(body: ExtensionManagementCommand) -> ExtensionPeerStatus:
  return await _manage_extension(body, None)


@ROUTER.post("/extension-management", include_in_schema=False, response_model=None)
async def reject_legacy_extension_management() -> typing.NoReturn:
  raise fastapi.HTTPException(
    status_code=fastapi.status.HTTP_410_GONE,
    detail="Extension management v1 is retired; use core.extension.management.v2",
  )
