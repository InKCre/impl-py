__all__ = ["ROUTER"]

import fastapi

from inkcre_core.business.organization import (
  RUMINATION_CAPABILITY,
  MEDIA_INTERPRETATION_CAPABILITY,
  RuminationBehaviorResolver,
  MediaInterpretationBehaviorResolver,
)
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.schemas.organization import RuminationRequest, MediaInterpretationRequest


ROUTER = fastapi.APIRouter(tags=["organization"])
PEER_INBOUND = PeerHTTPInbound(
  capability=RUMINATION_CAPABILITY,
  method="POST",
  path="/organization/ruminate",
)
PEER_INBOUNDS = (
  PEER_INBOUND,
  PeerHTTPInbound(
    capability=MEDIA_INTERPRETATION_CAPABILITY,
    method="POST",
    path="/organization/media-interpretation",
  ),
)


@ROUTER.post(
  "/organization/ruminate",
  status_code=fastapi.status.HTTP_204_NO_CONTENT,
)
async def ruminate(body: RuminationRequest) -> None:
  await RuminationBehaviorResolver.ruminate_local(body.block)


@ROUTER.post(
  "/organization/media-interpretation",
  status_code=fastapi.status.HTTP_204_NO_CONTENT,
)
async def interpret_media(body: MediaInterpretationRequest) -> None:
  await MediaInterpretationBehaviorResolver.interpret_local(
    body.block, recompute=body.recompute
  )
