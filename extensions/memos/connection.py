import fastapi
import pydantic

from app.business.peer.routes import peer_capability
from app.http import get_public_http_base_url
from app.middleware import require_peer_jwt


class MemosConnection(pydantic.BaseModel):
  server_url: str


def register_connection_route(router: fastapi.APIRouter) -> None:
  @router.get("/connection", dependencies=[fastapi.Depends(require_peer_jwt)])
  @peer_capability("memos.connection.v1")
  async def connection() -> MemosConnection:
    base = await get_public_http_base_url()
    if base is None:
      raise fastapi.HTTPException(
        status_code=409,
        detail="Configure this Core's Public HTTP Base URL before connecting Memos.",
      )
    return MemosConnection(server_url=f"{base}/memos")
