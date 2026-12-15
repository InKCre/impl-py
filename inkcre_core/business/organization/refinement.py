from __future__ import annotations

from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.resolver import Resolver
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.organization_behavior import (
  BehaviorAgentConfig,
  RelationWriteResult,
)

from ._shared import (
  Exploration,
  fetchsert_relation,
  has_directed_path,
  recent_relation_endpoint_ids,
  relation_result,
  require_distinct_blocks,
)
from .supersession import EDITED_RELATION

REFINES_RELATION = "refines"
REFINEMENT_BEHAVIOR = "core.organization.behavior.refinement.v1"
REFINEMENT_CONFIG_KEY = "core.organization.refinement"
REFINEMENT_CONFIG_SCHEMA = "core.organization.refinement.config.v1"

DeploymentConfigManager.register_schema(
  REFINEMENT_CONFIG_SCHEMA, BehaviorAgentConfig, keys=(REFINEMENT_CONFIG_KEY,)
)


class RefinementBehaviorResolver(
  Exploration,
  Resolver[str, str],
  rso_type=REFINEMENT_BEHAVIOR,
):
  config_key = REFINEMENT_CONFIG_KEY
  label = "organization behavior: refinement"
  request = "Determine only useful non-dominating refinement relations."
  organization_description = (
    "Relate useful compatible detail that refines but does not replace information."
  )
  judgment_contract = (
    "Both endpoints are complete addressable information units.",
    "They continue the same referent and evolvable subject.",
    "The refinement scope equals or is visibly contained by the predecessor scope.",
    "Their information roles and attribution remain compatible.",
    "The refinement adds reusable detail, constraints, explanation, or precision.",
    "The predecessor remains independently safe as a coarser description.",
  )

  @classmethod
  async def record_refinement(
    cls,
    refinement_block_id: BlockID,
    predecessor_block_id: BlockID,
  ) -> RelationWriteResult:
    async with graph_uow() as uow:
      await require_distinct_blocks(refinement_block_id, predecessor_block_id, uow)
      if await has_directed_path(
        predecessor_block_id,
        refinement_block_id,
        REFINES_RELATION,
        uow,
      ):
        raise ValueError(
          f"Cannot refine: an existing refines path runs from predecessor "
          f"{predecessor_block_id} to refinement {refinement_block_id}"
        )
      relation, created = await fetchsert_relation(
        refinement_block_id,
        predecessor_block_id,
        REFINES_RELATION,
        uow,
      )
      return relation_result(relation, created)

  @staticmethod
  async def _signals(limit: int) -> tuple[BlockID, ...]:
    return await recent_relation_endpoint_ids(limit, contents=(EDITED_RELATION,))
