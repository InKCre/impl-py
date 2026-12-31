from collections.abc import Generator
from contextlib import contextmanager

import fastapi

from inkcre_core.business.peer import (
  CapabilityDelegationUnavailable,
  PeerManager,
  PeerProtocolError,
)
from inkcre_core.business.peer.delegation import ERROR_HEADER, PeerCall
from inkcre_core.schemas.peer import PeerRef

from .validation import PageLimit, found, page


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
  limit: PageLimit = None, cursor: PeerRef | None = None
) -> dict[str, object]:
  return page("peers", await PeerManager.list_with_leases(limit=limit, cursor=cursor))


@ROUTER.get("/self")
async def get_self_peer() -> dict:
  return await get_peer(PeerManager.get_current_peer_ref())


@ROUTER.post("/self/wake", status_code=204)
async def wake_self(request: fastapi.Request) -> None:
  """Hint that an external writer committed. Never accepts SQL, IDs or parameters."""
  scheduler = getattr(request.app.state, "demand_scheduler", None)
  if scheduler is not None:
    scheduler.wake()


@ROUTER.get("/{peer_id}")
async def get_peer(peer_id: PeerRef) -> dict:
  return found(await PeerManager.get_with_lease(peer_id), f"Peer {peer_id} not found")
