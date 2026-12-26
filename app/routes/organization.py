__all__ = ["ROUTER"]

import fastapi

from app.business.peer.routes import peer_capability
from inkcre_core.business.organization import (
  RuminationBehaviorResolver,
  MediaInterpretationBehaviorResolver,
)
from inkcre_core.schemas.organization import RuminationRequest, MediaInterpretationRequest

from .peer import peer_errors


ROUTER = fastapi.APIRouter(tags=["organization"])


@ROUTER.post("/organization/ruminate", status_code=204)
@peer_capability(RuminationBehaviorResolver.peer_call.capability)
async def ruminate(body: RuminationRequest) -> None:
  with peer_errors(RuminationBehaviorResolver.peer_call):
    await RuminationBehaviorResolver.ruminate_local(body.block)


@ROUTER.post("/organization/media-interpretation", status_code=204)
@peer_capability(MediaInterpretationBehaviorResolver.peer_call.capability)
async def interpret_media(body: MediaInterpretationRequest) -> None:
  with peer_errors(MediaInterpretationBehaviorResolver.peer_call):
    await MediaInterpretationBehaviorResolver.interpret_local(
      body.block, recompute=body.recompute
    )
