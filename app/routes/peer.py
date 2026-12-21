from collections.abc import Generator
from contextlib import contextmanager
import typing

import fastapi

from inkcre_core.business.peer import (
  CapabilityDelegationUnavailable,
  PeerManager,
  PeerProtocolError,
)
from inkcre_core.business.peer.delegation import ERROR_HEADER, PeerCall
from inkcre_core.schemas.peer import PeerRef


ROUTER = fastapi.APIRouter(prefix="/peers", tags=["peer"])


@contextmanager
def peer_errors(call: PeerCall, target: PeerRef | None = None) -> Generator[None]:
  try:
    yield
  except CapabilityDelegationUnavailable as error:
    if target is None:
      raise
    raise fastapi.HTTPException(
      503, f"Peer {target} is unavailable for {call.name.lower()}"
    ) from error
  except PeerProtocolError as error:
    if target is None:
      raise
    raise fastapi.HTTPException(
      502, f"Could not confirm the {call.name.lower()} result on Peer {target}"
    ) from error
  except call.error as error:
    raise fastapi.HTTPException(502, str(error)) from error
  except RuntimeError as error:
    declared = call.failures.get(type(error))
    if declared is None:
      raise
    status, code = declared
    raise fastapi.HTTPException(status, str(error), headers={ERROR_HEADER: code}) from error


@ROUTER.get("")
async def list_peers(
  limit: int | None = fastapi.Query(None, gt=0), cursor: PeerRef | None = None
) -> dict[str, typing.Any]:
  peers, next_cursor = await PeerManager.list_with_leases(limit=limit, cursor=cursor)
  return {"peers": peers, "next_cursor": next_cursor}


@ROUTER.get("/self")
async def get_self_peer() -> dict:
  return await get_peer(PeerManager.get_current_peer_ref())


@ROUTER.get("/{peer_id}")
async def get_peer(peer_id: PeerRef) -> dict:
  result = await PeerManager.get_with_lease(peer_id)
  if result is None:
    raise fastapi.HTTPException(404, f"Peer {peer_id} not found")
  return result
