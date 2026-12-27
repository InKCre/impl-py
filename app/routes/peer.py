import typing

import fastapi

from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.peer import PeerRef


ROUTER = fastapi.APIRouter(prefix="/peers", tags=["peer"])


@ROUTER.get("")
async def list_peers(
  limit: int | None = fastapi.Query(None, gt=0), cursor: PeerRef | None = None
) -> dict[str, typing.Any]:
  peers, next_cursor = await PeerManager.list_with_leases(limit=limit, cursor=cursor)
  return {"peers": peers, "next_cursor": next_cursor}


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
  result = await PeerManager.get_with_lease(peer_id)
  if result is None:
    raise fastapi.HTTPException(404, f"Peer {peer_id} not found")
  return result
