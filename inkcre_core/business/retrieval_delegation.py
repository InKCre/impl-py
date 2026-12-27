"""Shared HTTP Peer contract for ranked retrieval."""

from typing import ClassVar

from pydantic import BaseModel, ValidationError

from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.pagination import RankedRequest
from inkcre_core.schemas.peer import PeerProtocolRequest, PeerProtocolResponse, PeerRef


class RetrievalDelegationError(RuntimeError):
  feature: ClassVar[str]

  def __init__(self, status: int | None = None) -> None:
    self.status = status
    reason = f"HTTP {status}" if status is not None else "an invalid response"
    super().__init__(f"{self.feature} retrieval Peer returned {reason}")


async def delegate_retrieval[T: BaseModel](
  request: RankedRequest,
  route_to_peer: PeerRef | None,
  *,
  capability: str,
  result_type: type[T],
  failure: type[RetrievalDelegationError],
) -> T | None:
  """Return None only for local execution. The executing Peer owns the cursor."""
  if route_to_peer is None or route_to_peer == PeerManager.get_current_peer_ref():
    return None

  payload = PeerProtocolRequest(body=request.model_dump(mode="json", exclude_none=True))
  result = await PeerManager.delegate(
    capability,
    payload.model_dump(mode="json", exclude_unset=True),
    route_to_peer=route_to_peer,
  )
  try:
    response = PeerProtocolResponse.model_validate(result)
    if response.status != 200:
      raise failure(response.status)
    return result_type.model_validate(response.body)
  except ValidationError as error:
    raise failure() from error
