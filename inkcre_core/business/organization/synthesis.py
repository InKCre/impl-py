from __future__ import annotations

import typing

from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.resolver import Resolver
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockID, BlockModel
from inkcre_core.schemas.organization_behavior import (
  BehaviorAgentConfig,
  SynthesisProposal,
  SynthesisWriteResult,
)

from ._shared import (
  Exploration,
  fetchsert_relation,
  recent_relation_endpoint_ids,
  relation_result,
)
from .summary import MATERIAL_SUMMARY_RELATION_PREFIX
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
    "Use summaries to find originals. Read and cite those originals for claims.",
    "Distinguish inference from observation and what evidence could change the judgment.",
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
      found = {block.id for block in (await uow.blocks.get_many(proposal.source_block_ids))}
      missing = tuple(source for source in proposal.source_block_ids if source not in found)
      if missing:
        raise ValueError(f"Synthesis source Blocks do not exist: {missing!r}")
      if proposal.previous_synthesis_block_id is not None:
        previous = await uow.blocks.get(proposal.previous_synthesis_block_id)
        if previous is None:
          raise ValueError("Previous synthesis Block does not exist")
        previous_basis = await cls._source_basis(previous, uow)
        if len(set(previous_basis)) < 2:
          raise ValueError("Previous synthesis has no valid multi-source basis")

      source_set = set(proposal.source_block_ids)
      summaries = await uow.relations.get_outgoing_many(
        source_set, to_ids=source_set, content_prefix=MATERIAL_SUMMARY_RELATION_PREFIX
      )
      if summaries:
        raise ValueError("A material and its summary cannot be independent sources")
      text_candidates = await uow.blocks.matching_content("core.text.v1", proposal.text)
      synthesis = None
      for candidate in text_candidates:
        if await cls._source_basis(candidate, uow) == source_set:
          synthesis = candidate
          break
      synthesis_created = synthesis is None
      if synthesis is None:
        synthesis = await uow.blocks.create(
          BlockForm(resolver="core.text.v1", content=proposal.text)
        )
      if synthesis.id is None:  # pragma: no cover - persisted Block invariant
        raise RuntimeError("Persisted synthesis Block has no ID")

      basis = []
      for source_block_id in sorted(source_set):
        relation, created = await fetchsert_relation(
          source_block_id,
          synthesis.id,
          SYNTHESIS_RELATION,
          uow,
        )
        basis.append(relation_result(relation, created))

      edited = None
      if (
        proposal.previous_synthesis_block_id is not None
        and proposal.previous_synthesis_block_id != synthesis.id
      ):
        relation, created = await fetchsert_relation(
          proposal.previous_synthesis_block_id,
          synthesis.id,
          EDITED_RELATION,
          uow,
        )
        edited = relation_result(relation, created)
      return SynthesisWriteResult(
        synthesis_block_id=synthesis.id,
        synthesis_created=synthesis_created,
        basis=tuple(basis),
        edited=edited,
      )

  @staticmethod
  async def _source_basis(
    synthesis: BlockModel,
    uow: GraphUnitOfWork,
  ) -> set[BlockID]:
    if synthesis.id is None:
      return set()
    return {
      relation.from_
      for relation in await uow.relations.get(
        synthesis.id, include_out=False, content=SYNTHESIS_RELATION
      )
    }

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
