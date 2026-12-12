from __future__ import annotations

import typing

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
  recent_relation_endpoint_ids,
  relation_result,
  require_distinct_blocks,
)

SUPPORTS_RELATION = "supports"
CHALLENGES_RELATION = "challenges"
EVIDENCE_STANCE_BEHAVIOR = "core.organization.behavior.evidence-stance.v1"
EVIDENCE_STANCE_CONFIG_KEY = "core.organization.evidence_stance"
EVIDENCE_STANCE_CONFIG_SCHEMA = "core.organization.evidence_stance.config.v1"

DeploymentConfigManager.register_schema(
  EVIDENCE_STANCE_CONFIG_SCHEMA,
  BehaviorAgentConfig,
  keys=(EVIDENCE_STANCE_CONFIG_KEY,),
)


class EvidenceStanceBehaviorResolver(
  Exploration,
  Resolver[str, str],
  rso_type=EVIDENCE_STANCE_BEHAVIOR,
):
  _signals = staticmethod(recent_relation_endpoint_ids)
  config_key = EVIDENCE_STANCE_CONFIG_KEY
  label = "organization behavior: evidence stance"
  request = "Determine only attributable evidence support or challenge relations."
  organization_description = (
    "Relate attributable evidence that supports or challenges an assertion."
  )
  judgment_contract = (
    "Evidence and assertion are complete addressable information units.",
    "The source is evidence and the target is an evaluable assertion.",
    "Their proposition and applicable scope are comparable.",
    "The evidence contributes reasons beyond establishing source fidelity; "
    "source authority alone is insufficient.",
    "Evidence provenance and speaker attribution remain recoverable.",
    "The stance is unambiguously support or challenge for the whole assertion.",
    "Duplicate, refinement, replacement, or topical proximity alone is insufficient.",
  )

  @classmethod
  async def record_evidence_stance(
    cls,
    evidence_block_id: BlockID,
    assertion_block_id: BlockID,
    stance: typing.Literal["supports", "challenges"],
  ) -> RelationWriteResult:
    async with graph_uow() as uow:
      await require_distinct_blocks(evidence_block_id, assertion_block_id, uow)
      opposite = CHALLENGES_RELATION if stance == SUPPORTS_RELATION else SUPPORTS_RELATION
      existing_opposite = await uow.relations.get_outgoing_many(
        (evidence_block_id,), to_ids=(assertion_block_id,), content=opposite
      )
      if existing_opposite:
        raise ValueError("The evidence/assertion pair already has the opposite stance")
      relation, created = await fetchsert_relation(
        evidence_block_id,
        assertion_block_id,
        stance,
        uow,
      )
      return relation_result(relation, created)
