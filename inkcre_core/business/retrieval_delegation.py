"""Shared HTTP Peer contract for ranked retrieval."""

from pydantic import ValidationError

from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.feature_retrieval import (
  FEATURE_RETRIEVAL_CAPABILITY,
  FeatureQuery,
  FeatureResult,
)
from inkcre_core.schemas.peer import PeerProtocolRequest, PeerProtocolResponse, PeerRef


class RetrievalDelegationError(RuntimeError):
  def __init__(self, status: int | None = None) -> None:
    self.status = status
    reason = f"HTTP {status}" if status is not None else "an invalid response"
    super().__init__(f"Feature retrieval Peer returned {reason}")


async def delegate_features(
  request: FeatureQuery, route_to_peer: PeerRef
) -> FeatureResult | None:
  """Return None only for local execution. The executing Peer owns the cursor."""
  if route_to_peer == PeerManager.get_current_peer_ref():
    return None

  payload = PeerProtocolRequest(body=request.model_dump(mode="json", exclude_none=True))
  result = await PeerManager.delegate(
    FEATURE_RETRIEVAL_CAPABILITY,
    payload.model_dump(mode="json", exclude_unset=True),
    route_to_peer=route_to_peer,
  )
  try:
    response = PeerProtocolResponse.model_validate(result)
    if response.status != 200:
      raise RetrievalDelegationError(response.status)
    return FeatureResult.model_validate(response.body)
  except ValidationError as error:
    raise RetrievalDelegationError() from error
