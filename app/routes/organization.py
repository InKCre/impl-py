"""Fixed local Organization HTTP inbounds."""

__all__ = ["ROUTER"]

import fastapi

from inkcre_core.business.organization import (
  RUMINATION_CAPABILITY,
  VIDEO_ORGANIZATION_CAPABILITY,
  RuminationBehaviorResolver,
  VideoOrganizationBehaviorResolver,
)
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.schemas.organization import RuminationRequest, VideoOrganizationRequest


ROUTER = fastapi.APIRouter(tags=["organization"])
PEER_INBOUND = PeerHTTPInbound(
  capability=RUMINATION_CAPABILITY,
  method="POST",
  path="/organization/ruminate",
)
PEER_INBOUNDS = (
  PEER_INBOUND,
  PeerHTTPInbound(
    capability=VIDEO_ORGANIZATION_CAPABILITY,
    method="POST",
    path="/organization/video",
  ),
)


@ROUTER.post(
  "/organization/ruminate",
  status_code=fastapi.status.HTTP_204_NO_CONTENT,
)
async def ruminate(body: RuminationRequest) -> None:
  await RuminationBehaviorResolver.ruminate_local(body.block)


@ROUTER.post(
  "/organization/video",
  status_code=fastapi.status.HTTP_204_NO_CONTENT,
)
async def organize_video(body: VideoOrganizationRequest) -> None:
  await VideoOrganizationBehaviorResolver.organize_local(
    body.block, recompute=body.recompute
  )
