"""Shared HTTP Peer contract for ranked retrieval."""

from typing import override
from inkcre_core.business.peer.delegation import PeerCall

from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.feature_retrieval import (
  FEATURE_RETRIEVAL_CAPABILITY,
  FeatureQuery,
  FeatureResult,
)
from inkcre_core.schemas.peer import PeerRef


class RetrievalDelegationError(RuntimeError):
  def __init__(self, status: int | None = None) -> None:
    self.status = status
    reason = f"HTTP {status}" if status is not None else "an invalid response"
    super().__init__(f"Feature retrieval Peer returned {reason}")


class _FeatureCall(PeerCall):
  @override
  def _rejected(self, status: int | None = None) -> RetrievalDelegationError:
    return RetrievalDelegationError(status)


feature_call = _FeatureCall(
  FEATURE_RETRIEVAL_CAPABILITY, "Feature retrieval", RetrievalDelegationError
)


async def delegate_features(
  request: FeatureQuery, route_to_peer: PeerRef
) -> FeatureResult | None:
  """Return None only for local execution. The executing Peer owns the cursor."""
  if route_to_peer == PeerManager.get_current_peer_ref():
    return None

  return await feature_call.result(
    route_to_peer, request.model_dump(mode="json", exclude_none=True), FeatureResult
  )
