"""Ordered, bounded breadth-first traversal of persisted components."""

from dataclasses import dataclass
from itertools import batched

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.info_base.relation import RelationID, RelationModel

FRONTIER_QUERY_SIZE = 200


@dataclass
class ComponentTraversal:
  """Share the exploration budget across seeds, reserving all existing seeds up front."""

  explored_blocks: set[BlockID]
  max_explored_blocks: int
  remaining_relations: int
  truncated: bool = False

  async def walk(
    self,
    seed: BlockID,
    uow: GraphUnitOfWork,
    *,
    contents: tuple[str, ...],
    include_non_tree_edges: bool = False,
  ) -> tuple[set[BlockID], tuple[RelationModel, ...]]:
    members = {seed}
    evidence: dict[RelationID, RelationModel] = {}
    frontier = [seed]
    while frontier and not self.truncated:
      following: list[BlockID] = []
      for chunk in batched(frontier, FRONTIER_QUERY_SIZE):
        # Read one extra incidence to distinguish exhaustion from exact completion.
        edges = await uow.relations.get_component_edges(
          chunk, contents=contents, limit=self.remaining_relations + 1
        )
        for current, relation in edges:
          if not self.remaining_relations:
            self.truncated = True
            break
          self.remaining_relations -= 1
          neighbor = (
            relation.to_block_id
            if relation.from_block_id == current
            else relation.from_block_id
          )
          if neighbor not in members:
            if (
              neighbor not in self.explored_blocks
              and len(self.explored_blocks) >= self.max_explored_blocks
            ):
              self.truncated = True
              break
            members.add(neighbor)
            self.explored_blocks.add(neighbor)
            following.append(neighbor)
          elif not include_non_tree_edges:
            continue
          if relation.id is not None:
            evidence[relation.id] = relation
        if self.truncated:
          break
      frontier = following
    return members, tuple(evidence.values())
