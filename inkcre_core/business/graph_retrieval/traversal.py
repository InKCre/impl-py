"""Ordered, bounded breadth-first traversal of persisted components."""

from collections import deque
from dataclasses import dataclass, field
from itertools import chain

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base import row_id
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
  _ready: dict[BlockID, list[tuple[BlockID, RelationModel]]] = field(
    default_factory=dict, init=False, repr=False
  )

  async def prefetch(
    self, roots: tuple[BlockID, ...], uow: GraphUnitOfWork, contents: tuple[str, ...]
  ) -> None:
    if self.truncated or len(roots) == 1:
      return
    rows = await uow.relations.get_component_edges(
      roots, contents=contents, limit=self.remaining_relations + 1
    )
    if len(rows) > self.remaining_relations:
      # The last root may be partial. Only the very first root can safely
      # use a partial list, as it already exhausts the entire budget.
      roots = roots[: max(1, roots.index(rows[-1][0]))]
    self._ready = {key: [] for key in roots}
    for edge in rows:
      if edge[0] not in self._ready:
        break
      self._ready[edge[0]].append(edge)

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
    queue = deque([seed])
    while queue and not self.truncated:
      chunk = tuple(queue.popleft() for _ in range(min(len(queue), FRONTIER_QUERY_SIZE)))
      if self._ready.keys() >= set(chunk):
        edges = chain.from_iterable(self._ready.pop(key) for key in chunk)
      else:
        edges = await uow.relations.get_component_edges(
          chunk, contents=contents, limit=self.remaining_relations + 1
        )
      for current, relation in edges:
        neighbor = (
          relation.to_block_id
          if relation.from_block_id == current
          else relation.from_block_id
        )
        if not self.remaining_relations or (
          neighbor not in self.explored_blocks
          and len(self.explored_blocks) >= self.max_explored_blocks
        ):
          self.truncated = True
          break
        self.remaining_relations -= 1
        if neighbor not in members:
          members.add(neighbor)
          self.explored_blocks.add(neighbor)
          queue.append(neighbor)
        elif not include_non_tree_edges:
          continue
        evidence[row_id(relation)] = relation
    return members, tuple(evidence.values())
