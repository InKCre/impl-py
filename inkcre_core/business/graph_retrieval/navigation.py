from collections import deque
from dataclasses import dataclass
from itertools import batched
import typing


from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.graph_navigation_retrieval import (
  DEFAULT_NEIGHBORHOOD_LIMIT,
  MAX_NEIGHBORHOOD_LIMIT,
  DEFAULT_MAX_HOPS,
  MAX_MAX_HOPS,
  DEFAULT_MAX_EXPLORED_BLOCKS,
  MAX_MAX_EXPLORED_BLOCKS,
  DEFAULT_MAX_EXPLORED_RELATIONS,
  BlockNeighborhood,
  ConnectedComponentsResult,
  ConnectedSeedComponent,
  GraphDirection,
  GraphModel,
  PathFound,
  PathLimitReached,
  PathNotFound,
  PathResult,
  RelationNeighborhood,
)
from inkcre_core.schemas.info_base.block import BlockID, BlockModel
from inkcre_core.schemas.info_base.relation import RelationID, RelationModel


FRONTIER_QUERY_SIZE = 200


type Endpoint = typing.Literal["from", "to"]
_ENDPOINTS: dict[GraphDirection, tuple[Endpoint, ...]] = {
  "out": ("from",),
  "in": ("to",),
  "both": ("from", "to"),
}
_REVERSE: dict[GraphDirection, GraphDirection] = {"in": "out", "out": "in", "both": "both"}


class _Frontier:
  """One side of a bidirectional breadth-first search."""

  def __init__(self, root: BlockID, direction: GraphDirection) -> None:
    self.endpoints = _ENDPOINTS[direction]
    self.pending = {root}
    self.depth = {root: 0}
    self.parents: dict[BlockID, tuple[BlockID, RelationModel]] = {}

  async def expand(
    self, other: "_Frontier", contents: typing.Collection[str], uow: GraphUnitOfWork
  ) -> BlockID | None:
    following: set[BlockID] = set()
    meeting: BlockID | None = None
    for chunk in batched(self.pending, FRONTIER_QUERY_SIZE):
      for endpoint in self.endpoints:
        relations = await uow.relations.get_endpoint_page(
          chunk, endpoint=endpoint, contents=contents, limit=MAX_MAX_EXPLORED_BLOCKS
        )
        for relation in relations:
          current, neighbor = relation.from_block_id, relation.to_block_id
          if endpoint == "to":
            current, neighbor = neighbor, current
          if neighbor in self.depth or relation.id is None:
            continue
          self.parents[neighbor] = (current, relation)
          self.depth[neighbor] = self.depth[current] + 1
          following.add(neighbor)
          # All new nodes have equal depth on this side. Keep the first shortest tie.
          if neighbor in other.depth and (
            meeting is None or other.depth[neighbor] < other.depth[meeting]
          ):
            meeting = neighbor
    self.pending = following
    return meeting

  def trace(self, current: BlockID) -> tuple[list[BlockID], list[RelationModel]]:
    blocks: list[BlockID] = []
    relations: list[RelationModel] = []
    while current in self.parents:
      current, relation = self.parents[current]
      blocks.append(current)
      relations.append(relation)
    return blocks, relations


@dataclass
class ComponentSearch:
  """Walk undirected components under one budget, reserving space for all seeds."""

  uow: GraphUnitOfWork
  contents: typing.Collection[str]
  explored: set[BlockID]
  max_blocks: int
  remaining: int
  truncated: bool = False

  async def _incident(self, current: BlockID) -> typing.AsyncIterator[RelationModel]:
    # Charge each direction in visit order, even when an edge was already seen.
    for endpoint in _ENDPOINTS["both"]:
      cursor: RelationID | None = None
      while not self.truncated:
        if not self.remaining:
          self.truncated = True
          return
        requested = min(FRONTIER_QUERY_SIZE, self.remaining + 1)
        page = await self.uow.relations.get_endpoint_page(
          (current,),
          endpoint=endpoint,
          contents=self.contents,
          cursor=cursor,
          limit=requested,
        )
        if len(page) > self.remaining:
          page = page[: self.remaining]
          self.truncated = True
        self.remaining -= len(page)
        for edge in page:
          yield edge
        if len(page) < requested:
          break
        cursor = page[-1].id

  async def walk(
    self, seed: BlockID, *, keep: typing.Literal["tree", "all"]
  ) -> tuple[set[BlockID], tuple[RelationModel, ...]]:
    members = {seed}
    frontier = deque((seed,))
    edges: dict[RelationID, RelationModel] = {}
    while frontier and not self.truncated:
      current = frontier.popleft()
      async for edge in self._incident(current):
        if edge.id is None:
          continue
        if keep == "all":
          edges[edge.id] = edge
        neighbor = edge.to_block_id if edge.from_block_id == current else edge.from_block_id
        if neighbor in members:
          continue
        if neighbor not in self.explored and len(self.explored) >= self.max_blocks:
          self.truncated = True
          break
        members.add(neighbor)
        self.explored.add(neighbor)
        frontier.append(neighbor)
        if keep == "tree":
          edges[edge.id] = edge
    return members, tuple(edges.values())


class GraphNavigationRetrievalManager:
  """Own bounded graph-navigation queries over persisted entities."""

  @classmethod
  async def get_random_block(
    cls,
  ) -> BlockModel | None:
    async with graph_uow() as uow:
      return await uow.blocks.get_random()

  @classmethod
  async def get_block_neighborhood(
    cls,
    focal_block: BlockID,
    *,
    direction: GraphDirection = "both",
    contents: typing.Collection[str] = (),
    limit: int = DEFAULT_NEIGHBORHOOD_LIMIT,
    cursor: RelationID | None = None,
  ) -> BlockNeighborhood | None:
    if not 1 <= limit <= MAX_NEIGHBORHOOD_LIMIT:
      raise ValueError(f"limit must be between 1 and {MAX_NEIGHBORHOOD_LIMIT}")
    async with graph_uow() as uow:
      rows = await uow.relations.get_endpoint_page(
        (focal_block,),
        endpoint="both" if direction == "both" else _ENDPOINTS[direction][0],
        contents=contents,
        cursor=cursor,
        limit=limit + 1,
      )
      page = rows[:limit]
      endpoint_ids = {focal_block}
      for relation in page:
        endpoint_ids.update((relation.from_block_id, relation.to_block_id))
      blocks = await uow.blocks.get_many(endpoint_ids)
      existing_ids = {block.id for block in blocks}
      if focal_block not in existing_ids:
        return None
      closed_relations = tuple(
        relation
        for relation in page
        if relation.from_block_id in existing_ids and relation.to_block_id in existing_ids
      )
      return BlockNeighborhood(
        focal_block=focal_block,
        graph=GraphModel(blocks=blocks, relations=closed_relations),
        next_cursor=page[-1].id if len(rows) > limit else None,
      )

  @classmethod
  async def get_relation_neighborhood(
    cls,
    focal_relation: RelationID,
  ) -> RelationNeighborhood | None:
    async with graph_uow() as uow:
      relation = await uow.relations.get_by_id(focal_relation)
      if relation is None:
        return None
      blocks = await uow.blocks.get_many((relation.from_block_id, relation.to_block_id))
      if {block.id for block in blocks} != {relation.from_block_id, relation.to_block_id}:
        return None
      return RelationNeighborhood(
        focal_relation=focal_relation,
        graph=GraphModel(blocks=blocks, relations=(relation,)),
      )

  @classmethod
  async def get_connected_components(
    cls,
    seed_block_ids: typing.Collection[BlockID],
    *,
    contents: typing.Collection[str],
    max_explored_blocks: int = DEFAULT_MAX_EXPLORED_BLOCKS,
    max_explored_relations: int = DEFAULT_MAX_EXPLORED_RELATIONS,
  ) -> ConnectedComponentsResult:
    """Partition existing seeds by bounded undirected exact-content reachability."""
    seeds = tuple(dict.fromkeys(seed_block_ids))
    relation_contents = tuple(dict.fromkeys(contents))
    if not relation_contents:
      raise ValueError("contents must not be empty")
    if max_explored_blocks < 1 or max_explored_relations < 1:
      raise ValueError("exploration bounds must be positive")
    if len(seeds) > max_explored_blocks:
      raise ValueError("seed blocks exceed max_explored_blocks")
    async with graph_uow() as uow:
      pending = await uow.blocks.existing_ids(seeds)
      missing = tuple(seed for seed in seeds if seed not in pending)
      search = ComponentSearch(
        uow, relation_contents, pending.copy(), max_explored_blocks, max_explored_relations
      )
      proof_relations: list[RelationModel] = []
      components: list[ConnectedSeedComponent] = []
      for seed in seeds:
        if seed not in pending:
          continue
        members, tree = await search.walk(seed, keep="tree")
        proof_relations.extend(tree)
        pending.difference_update(members)
        component_seeds = tuple(seed_id for seed_id in seeds if seed_id in members)
        components.append(
          ConnectedSeedComponent(
            seed_block_ids=component_seeds,
            member_block_ids=tuple(sorted(members)),
          )
        )

      proof_blocks = await uow.blocks.get_many(search.explored)
      return ConnectedComponentsResult(
        components=tuple(components),
        proof_graph=GraphModel(
          blocks=proof_blocks,
          relations=tuple(proof_relations),
        ),
        missing_seed_block_ids=missing,
        truncated=search.truncated,
      )

  @classmethod
  async def find_path(  # noqa: PLR0913
    cls,
    from_block: BlockID,
    to_block: BlockID,
    *,
    direction: GraphDirection = "both",
    contents: typing.Collection[str] = (),
    max_hops: int = DEFAULT_MAX_HOPS,
    max_explored_blocks: int = DEFAULT_MAX_EXPLORED_BLOCKS,
  ) -> PathResult:
    if not 0 <= max_hops <= MAX_MAX_HOPS:
      raise ValueError(f"max_hops must be between 0 and {MAX_MAX_HOPS}")
    if not 1 <= max_explored_blocks <= MAX_MAX_EXPLORED_BLOCKS:
      raise ValueError(
        f"max_explored_blocks must be between 1 and {MAX_MAX_EXPLORED_BLOCKS}"
      )
    async with graph_uow() as uow:
      if from_block == to_block:
        endpoints = await uow.blocks.get_many((from_block,))
        if not endpoints:
          return PathNotFound()
        return PathFound(
          graph=GraphModel(blocks=endpoints, relations=()),
          block_path=(from_block,),
          relation_path=(),
        )

      if len(await uow.blocks.existing_ids((from_block, to_block))) != 2:
        return PathNotFound()
      forward = _Frontier(from_block, direction)
      backward = _Frontier(to_block, _REVERSE[direction])
      # Each expansion increases the combined depth by exactly one hop.
      for _ in range(max_hops):
        side, other = sorted((forward, backward), key=lambda side: len(side.pending))
        meeting = await side.expand(other, contents, uow)
        if len(forward.depth.keys() | backward.depth.keys()) > max_explored_blocks:
          return PathLimitReached()
        if meeting is not None:
          before, incoming = forward.trace(meeting)
          after, outgoing = backward.trace(meeting)
          block_path = (*reversed(before), meeting, *after)
          relations = (*reversed(incoming), *outgoing)
          blocks = await uow.blocks.get_many(block_path)
          if {block.id for block in blocks} != set(block_path):
            return PathNotFound()
          return PathFound(
            graph=GraphModel(blocks=blocks, relations=relations),
            block_path=block_path,
            relation_path=tuple(typing.cast(RelationID, row.id) for row in relations),
          )
        if not side.pending:
          return PathNotFound()
      return PathLimitReached()
