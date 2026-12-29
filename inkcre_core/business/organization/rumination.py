from __future__ import annotations

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.peer.delegation import PeerCall
from inkcre_core.schemas.ai import UserMessage
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.organization import RuminationConfig, RuminationRequest
from inkcre_core.schemas.peer import PeerRef

from ._shared import (
  AutomaticBehavior,
  Neighborhood,
  context_part,
  material_ids,
  merge_seed_categories,
)
from .contracts import (
  ORGANIZATION_ERRORS,
  OrganizationDelegationError,
  OrganizationExecutionError,
)

RUMINATION_CONFIG_KEY = "core.organization.rumination"
RUMINATION_CONFIG_SCHEMA = "core.organization.rumination.config.v1"
RUMINATION_CAPABILITY = "core.organization.rumination.v1"
RUMINATION_BEHAVIOR = "core.organization.behavior.rumination.v1"


class RuminationBehaviorResolver(
  AutomaticBehavior,
  rso_type=RUMINATION_BEHAVIOR,
):
  agent_config = DeploymentConfig(
    RUMINATION_CONFIG_KEY, RUMINATION_CONFIG_SCHEMA, RuminationConfig
  )
  peer_call = PeerCall(
    RUMINATION_CAPABILITY,
    "Rumination",
    OrganizationDelegationError,
    failures=ORGANIZATION_ERRORS,
  )

  organization_description = (
    "Open-ended reconsideration of one information Block that may add a useful graph."
  )

  label = "organization behavior: rumination"

  @staticmethod
  async def _signals(limit: int) -> tuple[BlockID, ...]:
    return merge_seed_categories(
      limit, await material_ids(limit), await material_ids(1, random=True)
    )

  @classmethod
  async def ruminate(
    cls,
    block_id: BlockID,
    *,
    route_to_peer: PeerRef | None = None,
  ) -> None:
    """Execute locally unless the caller explicitly selects another Peer."""
    request = RuminationRequest(block=block_id)
    if route_to_peer is None or route_to_peer == PeerManager.get_current_peer_ref():
      await cls.ruminate_local(request.block)
      return

    await cls.peer_call.empty(route_to_peer, request.model_dump(mode="json"))

  @classmethod
  async def ruminate_local(cls, block_id: BlockID) -> None:
    await cls._consider(block_id)

  @classmethod
  async def _build_initial_message(cls, block_id: BlockID) -> UserMessage | None:
    neighborhood = await Neighborhood.load(block_id, "rumination")
    block = neighborhood.block
    try:
      focal_text = await ResolverManager.get(block).get_text(materialize_missing=False)
    except (UnknownResolverError, UnsupportedResolverCapability):
      return None
    except Exception as error:
      raise OrganizationExecutionError(
        "Rumination could not understand focal Block"
      ) from error
    if focal_text is None or not focal_text.strip():
      return None

    context = {
      "request": "ruminate",
      "focal_block": {
        "id": block_id,
        "resolver": block.resolver,
        "text": focal_text,
      },
      "direct_relations": await neighborhood.describe(),
      "available_draft_resolvers": [
        {
          "resolver": capability.resolver,
          "description": capability.description,
        }
        for capability in ResolverManager.get_draft_capabilities()
      ],
    }
    return UserMessage(content=(context_part(context),))
