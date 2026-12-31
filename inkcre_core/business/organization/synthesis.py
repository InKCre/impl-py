from __future__ import annotations

from collections import defaultdict
import typing

from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base import BlockForm, BlockID, row_id
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.schemas.organization_behavior import (
  SynthesisProposal,
  SynthesisWriteResult,
)

from ._shared import (
  Exploration,
  exploration_config,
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


class SynthesisBehaviorResolver(
  Exploration,
  rso_type=SYNTHESIS_BEHAVIOR,
):
  agent_config = exploration_config(SYNTHESIS_CONFIG_KEY, SYNTHESIS_CONFIG_SCHEMA)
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
    sources = set(proposal.source_block_ids)
    ordered = sorted(sources)
    async with graph_uow() as uow:
      await uow.blocks.acquire_transaction_lock(f"organization.synthesis:{ordered}")
      previous = proposal.previous_synthesis_block_id
      required = sources if previous is None else sources | {previous}
      found = await uow.blocks.existing_ids(required)
      missing = tuple(source for source in proposal.source_block_ids if source not in found)
      if missing:
        raise ValueError(f"Synthesis source Blocks do not exist: {missing!r}")
      if previous is not None and previous not in found:
        raise ValueError("Previous synthesis Block does not exist")

      summaries = await uow.relations.get_for_endpoints(
        sources, endpoint="to", content_prefix=MATERIAL_SUMMARY_RELATION_PREFIX
      )
      if summaries:
        originals = sorted(
          {edge.from_block_id for edge in summaries if edge.from_block_id is not None}
        )
        raise ValueError(
          "Summaries are not independent sources. Read and cite the original Blocks "
          f"instead: {originals}"
        )
      ids = await uow.blocks.matching_content_ids("core.text.v1", proposal.text)
      targets = ids if previous is None else (*ids, previous)
      origins: dict[BlockID, dict[BlockID, list[RelationModel]]] = defaultdict(dict)
      for edge in await uow.relations.get_for_endpoints(
        targets, endpoint="to", contents=(SYNTHESIS_RELATION,)
      ):
        origins[edge.to_block_id].setdefault(edge.from_block_id, []).append(edge)
      if previous is not None and len(origins[previous]) < 2:
        raise ValueError("Previous synthesis has no valid multi-source basis")

      synthesis_id = next((key for key in ids if origins[key].keys() == sources), None)
      synthesis_created = synthesis_id is None
      if synthesis_id is None:
        synthesis = await uow.blocks.create(
          BlockForm(resolver="core.text.v1", content=proposal.text)
        )
        synthesis_id = row_id(synthesis)
        rows = await uow.relations.create_many(
          RelationCreateForm(
            from_block_id=source, to_block_id=synthesis_id, content=SYNTHESIS_RELATION
          )
          for source in ordered
        )
        basis = [relation_result(row, True) for row in rows]
      else:
        basis = []
        for source in ordered:
          matches = origins[synthesis_id][source]
          if len(matches) == 1:
            basis.append(relation_result(matches[0], False))
          else:
            # Keep the repository's single-match check for ambiguous persisted edges.
            basis.append(
              await fetchsert_relation(source, synthesis_id, SYNTHESIS_RELATION, uow)
            )

      edited = None
      if previous is not None and previous != synthesis_id:
        edited = await fetchsert_relation(previous, synthesis_id, EDITED_RELATION, uow)
      return SynthesisWriteResult(
        synthesis_block_id=synthesis_id,
        synthesis_created=synthesis_created,
        basis=tuple(basis),
        edited=edited,
      )

  @staticmethod
  async def _signals(limit: int) -> tuple[BlockID, ...]:
    endpoints = await recent_relation_endpoint_ids(limit)
    # These unique endpoints precede every affected synthesis in the seed queue.
    if not endpoints or len(endpoints) >= limit:
      return endpoints
    async with graph_uow() as uow:
      affected = await uow.relations.get_outgoing_many(
        endpoints, content=SYNTHESIS_RELATION
      )
    return endpoints + tuple(edge.to_block_id for edge in affected)
