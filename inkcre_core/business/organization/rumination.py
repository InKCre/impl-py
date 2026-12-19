from __future__ import annotations

import typing

import pydantic

from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.resolver import (
  Resolver,
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.libs.obsrv.main import get_logger
from inkcre_core.schemas.ai import JSONValue, UserMessage
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.organization import RuminationConfig, RuminationRequest
from inkcre_core.schemas.organization_behavior import CandidateWriteResult
from inkcre_core.schemas.peer import PeerProtocolRequest, PeerProtocolResponse, PeerRef

from ._shared import (
  Neighborhood,
  context_part,
  configured_agent_available,
  continue_after_seed_failure,
  record_candidate,
  run_configured_agent,
  select_seeds,
)
from .contracts import (
  OrganizationDelegationError,
  OrganizationExecutionError,
)

LOGGER = get_logger().getChild(__name__)

RUMINATION_CONFIG_KEY = "core.organization.rumination"
RUMINATION_CONFIG_SCHEMA = "core.organization.rumination.config.v1"
RUMINATION_CAPABILITY = "core.organization.rumination.v1"
RUMINATION_BEHAVIOR = "core.organization.behavior.rumination.v1"

DeploymentConfigManager.register_schema(
  RUMINATION_CONFIG_SCHEMA, RuminationConfig, keys=(RUMINATION_CONFIG_KEY,)
)


class RuminationBehaviorResolver(
  Resolver[str, str],
  rso_type=RUMINATION_BEHAVIOR,
):
  organization_description = (
    "Open-ended reconsideration of one information Block that may add a useful graph."
  )

  async def get_text(
    self,
    *,
    context: typing.Literal["default", "lexical"] = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context, refresh, materialize_missing
    return self.organization_description

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "organization behavior: rumination"

  @classmethod
  async def record_candidate(
    cls,
    block_id: BlockID,
  ) -> CandidateWriteResult:
    return await record_candidate(cls.__rsotype__, block_id)

  @classmethod
  async def can_run_automatic(cls) -> bool:
    return await configured_agent_available(RUMINATION_CONFIG_KEY, RuminationConfig)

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

    payload = PeerProtocolRequest(
      body=typing.cast(JSONValue, request.model_dump(mode="json"))
    )
    result = await PeerManager.delegate(
      RUMINATION_CAPABILITY,
      typing.cast(JSONValue, payload.model_dump(mode="json", exclude_unset=True)),
      route_to_peer=route_to_peer,
    )
    try:
      response = PeerProtocolResponse.model_validate(result)
    except pydantic.ValidationError as error:
      raise OrganizationDelegationError(
        "Rumination Peer returned an invalid response"
      ) from error
    if response.status != 204 or "body" in response.model_fields_set:
      raise OrganizationDelegationError(f"Rumination Peer returned HTTP {response.status}")

  @classmethod
  async def ruminate_local(cls, block_id: BlockID) -> None:
    initial_message = await cls._build_initial_message(block_id)
    if initial_message is None:
      return
    await run_configured_agent(
      RUMINATION_CONFIG_KEY,
      RuminationConfig,
      initial_message,
    )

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
