from __future__ import annotations

from collections import defaultdict
import typing

from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.resolver import Resolver
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockID
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.schemas.organization_behavior import (
  BehaviorAgentConfig,
  SynthesisProposal,
  SynthesisWriteResult,
)

from ._shared import (
  Exploration,
  _block_id,
  fetchsert_relation,
  recent_relation_endpoint_ids,
  relation_result,
)
from .supersession import EDITED_RELATION

SYNTHESIS_RELATION = "synthesis"
SYNTHESIS_BEHAVIOR = "core.organization.behavior.synthesis.v1"
SYNTHESIS_CONFIG_KEY = "core.organization.synthesis"
SYNTHESIS_CONFIG_SCHEMA = "core.organization.synthesis.config.v1"

DeploymentConfigManager.register_schema(
  SYNTHESIS_CONFIG_SCHEMA, BehaviorAgentConfig, keys=(SYNTHESIS_CONFIG_KEY,)
)


class SynthesisBehaviorResolver(
  Exploration,
  Resolver[str, str],
  rso_type=SYNTHESIS_BEHAVIOR,
):
  config_key = SYNTHESIS_CONFIG_KEY
  label = "organization behavior: synthesis"
  request = "Create only provenance-preserving, reusable multi-source synthesis."
  organization_description = (
    "Create reusable multi-source information while preserving exact source basis."
  )
  judgment_contract = (
    "The result is independently useful information, not a list of related sources.",
    "Every source materially contributes content, attribution, or uncertainty.",
    "Source disagreements, uncertainty, and speaker attribution remain visible.",
    "Scopes are compatible or their differences are explicitly preserved.",
    "Duplicate-connected copies do not multiply independent corroboration.",
    "No existing synthesis already provides the same reusable distinction.",
    "Observed past use and recurrence make future reuse plausible.",
  )

  @classmethod
  async def create_synthesis(
    cls,
    text: str,
    source_block_ids: typing.Collection[BlockID],
    previous_synthesis_block_id: BlockID | None = None,
  ) -> SynthesisWriteResult:
    proposal = SynthesisProposal(
      text=text,
      source_block_ids=tuple(source_block_ids),
      previous_synthesis_block_id=previous_synthesis_block_id,
    )
    async with graph_uow() as uow:
      sources = set(proposal.source_block_ids)
      previous = proposal.previous_synthesis_block_id
      required = sources if previous is None else sources | {previous}
      found = await uow.blocks.existing_ids(required)
      missing = tuple(source for source in proposal.source_block_ids if source not in found)
      if missing:
        raise ValueError(f"Synthesis source Blocks do not exist: {missing!r}")
      if previous is not None and previous not in found:
        raise ValueError("Previous synthesis Block does not exist")

      candidates = await uow.blocks.matching_content("core.text.v1", proposal.text)
      ids = [_block_id(block) for block in candidates]
      targets = ids if previous is None else [*ids, previous]
      origins: dict[BlockID, dict[BlockID, list[RelationModel]]] = defaultdict(dict)
      for edge in await uow.relations.get_for_endpoints(
        targets, endpoint="to", contents=(SYNTHESIS_RELATION,)
      ):
        origins[edge.to_].setdefault(edge.from_, []).append(edge)
      if previous is not None and len(origins[previous]) < 2:
        raise ValueError("Previous synthesis has no valid multi-source basis")

      synthesis_id = next((key for key in ids if origins[key].keys() == sources), None)
      synthesis_created = synthesis_id is None
      if synthesis_id is None:
        synthesis = await uow.blocks.create(
          BlockForm(resolver="core.text.v1", content=proposal.text)
        )
        synthesis_id = _block_id(synthesis)
        rows = await uow.relations.create_many(
          RelationCreateForm(from_=source, to_=synthesis_id, content=SYNTHESIS_RELATION)
          for source in sorted(sources)
        )
        basis = [relation_result(row, True) for row in rows]
      else:
        basis = []
        for source in sorted(sources):
          matches = origins[synthesis_id][source]
          if len(matches) == 1:
            basis.append(relation_result(matches[0], False))
          else:
            # Keep the repository's single-match check for ambiguous persisted edges.
            row, created = await fetchsert_relation(
              source, synthesis_id, SYNTHESIS_RELATION, uow
            )
            basis.append(relation_result(row, created))

      edited = None
      if previous is not None and previous != synthesis_id:
        relation, created = await fetchsert_relation(
          previous,
          synthesis_id,
          EDITED_RELATION,
          uow,
        )
        edited = relation_result(relation, created)
      return SynthesisWriteResult(
        synthesis_block_id=synthesis_id,
        synthesis_created=synthesis_created,
        basis=tuple(basis),
        edited=edited,
      )

  @staticmethod
  async def _signals(limit: int) -> tuple[BlockID, ...]:
    endpoints = await recent_relation_endpoint_ids(limit)
    if not endpoints:
      return ()
    async with graph_uow() as uow:
      affected = tuple(
        relation.to_
        for relation in await uow.relations.get_outgoing_many(
          endpoints, content=SYNTHESIS_RELATION
        )
      )
    return tuple(dict.fromkeys((*endpoints, *affected)))
