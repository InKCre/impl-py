__all__ = ["ROUTER"]

import fastapi

from inkcre_core.business.organization import (
  RuminationBehaviorResolver,
  MediaInterpretationBehaviorResolver,
)
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.schemas.organization import RuminationRequest, MediaInterpretationRequest

from .peer import peer_errors


ROUTER = fastapi.APIRouter(tags=["organization"])
PEER_INBOUND = PeerHTTPInbound(
  RuminationBehaviorResolver.peer_call.capability, "POST", "/organization/ruminate"
)
MEDIA = PeerHTTPInbound(
  MediaInterpretationBehaviorResolver.peer_call.capability,
  "POST",
  "/organization/media-interpretation",
)
PEER_INBOUNDS = (PEER_INBOUND, MEDIA)


@ROUTER.post(PEER_INBOUND.path, status_code=204)
async def ruminate(body: RuminationRequest) -> None:
  with peer_errors(RuminationBehaviorResolver.peer_call):
    await RuminationBehaviorResolver.ruminate_local(body.block)


@ROUTER.post(MEDIA.path, status_code=204)
async def interpret_media(body: MediaInterpretationRequest) -> None:
  with peer_errors(MediaInterpretationBehaviorResolver.peer_call):
    await MediaInterpretationBehaviorResolver.interpret_local(
      body.block, recompute=body.recompute
    )
