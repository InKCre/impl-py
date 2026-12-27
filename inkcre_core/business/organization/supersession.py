from __future__ import annotations

from graphlib import CycleError, TopologicalSorter

from inkcre_core.business.graph_retrieval import GraphNavigationRetrievalManager
from inkcre_core.schemas.graph_navigation_retrieval import (
  DEFAULT_MAX_EXPLORED_BLOCKS,
  DEFAULT_MAX_EXPLORED_RELATIONS,
)
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.organization_behavior import (
  RelationWriteResult,
  SupersessionLineage,
)

from ._shared import (
  Exploration,
  exploration_config,
  recent_relation_endpoint_ids,
  record_predecessor,
)

SUPERSEDES_RELATION = "supersedes"
EDITED_RELATION = "edited"
SUPERSESSION_BEHAVIOR = "core.organization.behavior.supersession.v1"
SUPERSESSION_CONFIG_KEY = "core.organization.supersession"
SUPERSESSION_CONFIG_SCHEMA = "core.organization.supersession.config.v1"


async def recent_edit_endpoints(limit: int) -> tuple[BlockID, ...]:
  return await recent_relation_endpoint_ids(limit, contents=(EDITED_RELATION,))


class SupersessionBehaviorResolver(
  Exploration,
  rso_type=SUPERSESSION_BEHAVIOR,
):
  agent_config = exploration_config(SUPERSESSION_CONFIG_KEY, SUPERSESSION_CONFIG_SCHEMA)
  label = "organization behavior: supersession"
  request = "Determine only well-supported scoped supersession relations."
  organization_description = (
    "Relate a semantic successor that fully replaces one predecessor in scope."
  )
  judgment_contract = (
    "Both endpoints are complete addressable information units.",
    "They continue the same referent and evolvable subject.",
    "The successor covers the predecessor's complete applicable scope.",
    "Semantic order, not collection time, identifies successor and predecessor.",
    "The successor has authority for this subject and scope.",
    "Continuing to use the predecessor as current would be wrong.",
  )

  @classmethod
  async def record_supersession(
    cls,
    successor_block_id: BlockID,
    predecessor_block_id: BlockID,
  ) -> RelationWriteResult:
    return await record_predecessor(
      successor_block_id,
      predecessor_block_id,
      SUPERSEDES_RELATION,
      f"Cannot supersede: an existing supersedes path runs from predecessor "
      f"{predecessor_block_id} to successor {successor_block_id}",
    )

  async def read_lineage(
    self,
    focal_block_id: BlockID,
    *,
    max_explored_blocks: int = DEFAULT_MAX_EXPLORED_BLOCKS,
    max_explored_relations: int = DEFAULT_MAX_EXPLORED_RELATIONS,
  ) -> SupersessionLineage:
    """Read supersedes history; incomplete or cyclic graphs have no current frontier."""
    result = await GraphNavigationRetrievalManager.get_connected_components(
      (focal_block_id,),
      contents=(SUPERSEDES_RELATION,),
      max_explored_blocks=max_explored_blocks,
      max_explored_relations=max_explored_relations,
      include_non_tree_edges=True,
    )
    if result.missing_seed_block_ids:
      raise ValueError("Focal Block does not exist")

    # A successor points to the version it supersedes. Only nodes with no
    # incoming edge can be current, including an isolated focal block.
    lineage: TopologicalSorter[BlockID] = TopologicalSorter()
    lineage.add(focal_block_id)
    for edge in result.proof_graph.relations:
      lineage.add(edge.to_block_id, edge.from_block_id)
    cycle_detected = False
    try:
      lineage.prepare()
    except CycleError:
      cycle_detected = True
    return SupersessionLineage(
      graph=result.proof_graph,
      current_block_ids=(
        () if result.truncated or cycle_detected else tuple(sorted(lineage.get_ready()))
      ),
      truncated=result.truncated,
      cycle_detected=cycle_detected,
    )

  _signals = staticmethod(recent_edit_endpoints)
