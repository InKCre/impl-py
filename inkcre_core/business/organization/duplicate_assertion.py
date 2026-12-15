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
  relation_result,
  require_distinct_blocks,
)

DUPLICATES_ASSERTION_RELATION = "duplicates assertion"
DUPLICATE_ASSERTION_BEHAVIOR = "core.organization.behavior.duplicate-assertion.v1"
DUPLICATE_ASSERTION_CONFIG_KEY = "core.organization.duplicate_assertion"
DUPLICATE_ASSERTION_CONFIG_SCHEMA = "core.organization.duplicate_assertion.config.v1"

DeploymentConfigManager.register_schema(
  DUPLICATE_ASSERTION_CONFIG_SCHEMA,
  BehaviorAgentConfig,
  keys=(DUPLICATE_ASSERTION_CONFIG_KEY,),
)


class DuplicateAssertionBehaviorResolver(
  Exploration,
  Resolver[str, str],
  rso_type=DUPLICATE_ASSERTION_BEHAVIOR,
):
  config_key = DUPLICATE_ASSERTION_CONFIG_KEY
  label = "organization behavior: duplicate assertion"
  request = (
    "Record only whole-Block duplicate assertions from the same provenance occurrence."
  )
  organization_description = (
    "Relate whole-Block assertions copied from the same provenance occurrence."
  )
  judgment_contract = (
    "Both Blocks completely and independently address the compared assertion.",
    "Referent, predicate, polarity, force, units, and material qualifiers match.",
    "Applicable scope, time, version, environment, and attribution are compatible.",
    "Both assertions ultimately derive from the same observable provenance occurrence.",
    "Neither Block adds independent evidence, reasoning, or authoritative decision.",
    "No material asymmetric information gain is hidden by the relation.",
    "The relation prevents evidence multiplication or restores useful provenance paths.",
  )

  @classmethod
  async def record_duplicate_assertion(
    cls,
    left_block_id: BlockID,
    right_block_id: BlockID,
  ) -> RelationWriteResult:
    async with graph_uow() as uow:
      await require_distinct_blocks(left_block_id, right_block_id, uow)
      from_, to_ = sorted((left_block_id, right_block_id))
      relation, created = await fetchsert_relation(
        from_,
        to_,
        DUPLICATES_ASSERTION_RELATION,
        uow,
      )
      return relation_result(relation, created)
