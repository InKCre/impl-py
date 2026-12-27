"""Shared HTTP Peer contract for ranked retrieval."""

from dataclasses import dataclass
from typing import ClassVar, override

from pydantic import BaseModel

from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.pagination import RankedRequest
from inkcre_core.schemas.peer import PeerRef
from inkcre_core.business.peer.delegation import PeerCall


class RetrievalDelegationError(RuntimeError):
  feature: ClassVar[str]

  def __init__(self, status: int | None = None) -> None:
    self.status = status
    reason = f"HTTP {status}" if status is not None else "an invalid response"
    super().__init__(f"{self.feature} retrieval Peer returned {reason}")


@dataclass(frozen=True)
class RetrievalCall(PeerCall):
  error: type[RetrievalDelegationError]

  @override
  def _rejected(self, status: int | None = None) -> RetrievalDelegationError:
    return self.error(status)

  async def delegate[T: BaseModel](
    self, request: RankedRequest, route_to_peer: PeerRef | None, result_type: type[T]
  ) -> T | None:
    """Only the executing Peer can decode the cursor."""
    if route_to_peer is None or route_to_peer == PeerManager.get_current_peer_ref():
      return None
    return await self.result(
      route_to_peer, request.model_dump(mode="json", exclude_none=True), result_type
    )
