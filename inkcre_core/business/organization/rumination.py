from __future__ import annotations

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.peer.delegation import PeerCall
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.schemas.ai import UserMessage
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.organization import RuminationConfig, RuminationRequest
from inkcre_core.schemas.peer import PeerRef

from ._shared import (
  Neighborhood,
  context_part,
  configured_agent_available,
  continue_after_seed_failure,
  BehaviorResolver,
  run_configured_agent,
  select_seeds,
)
from .contracts import (
  ORGANIZATION_ERRORS,
  OrganizationDelegationError,
  OrganizationExecutionError,
)

LOGGER = DiagnosticLogger(f"inkcre.{__name__}")

RUMINATION_CONFIG_KEY = "core.organization.rumination"
RUMINATION_CONFIG_SCHEMA = "core.organization.rumination.config.v1"
RUMINATION_CAPABILITY = "core.organization.rumination.v1"
RUMINATION_BEHAVIOR = "core.organization.behavior.rumination.v1"


class RuminationBehaviorResolver(
  BehaviorResolver,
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

  @classmethod
  async def can_run_automatic(cls) -> bool:
    return await configured_agent_available(cls.agent_config)

  @classmethod
  async def run_automatic(cls, max_seeds: int) -> None:
    for seed in await select_seeds(cls.__rsotype__, max_seeds, LOGGER):
      with continue_after_seed_failure(LOGGER, cls.__rsotype__, seed):
        await cls.ruminate_local(seed)
        LOGGER.info(
          "organization.seed.considered",
          extra={
            "behavior": cls.__rsotype__,
            "seed_block_ids": (seed,),
            "outcome": "considered",
            "reason": "agent_completed",
          },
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
    initial_message = await cls._build_initial_message(block_id)
    if initial_message is None:
      return
    await run_configured_agent(cls.agent_config, initial_message)

  @classmethod
  async def _build_initial_message(cls, block_id: BlockID) -> UserMessage | None:
    neighborhood = await Neighborhood.load(block_id, "rumination")
    block = neighborhood.block
    try:
      focal_text = await ResolverManager.get(block).get_text()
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
