from collections import deque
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
          current, neighbor = relation.from_, relation.to_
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
      focal = await uow.blocks.get(focal_block)
      if focal is None:
        return None

      by_id: dict[RelationID, RelationModel] = {}
      for endpoint in _ENDPOINTS[direction]:
        rows = await uow.relations.get_endpoint_page(
          (focal_block,),
          endpoint=endpoint,
          contents=contents,
          cursor=cursor,
          limit=limit + 1,
        )
        by_id.update((row.id, row) for row in rows if row.id is not None)
      ids = sorted(by_id, reverse=True)
      page = [by_id[key] for key in ids[:limit]]
      endpoint_ids = {focal_block}
      for relation in page:
        endpoint_ids.update((relation.from_, relation.to_))
      blocks = await uow.blocks.get_many(endpoint_ids)
      existing_ids = {block.id for block in blocks}
      closed_relations = tuple(
        relation
        for relation in page
        if relation.from_ in existing_ids and relation.to_ in existing_ids
      )
      next_cursor = ids[limit - 1] if len(ids) > limit else None
      return BlockNeighborhood(
        focal_block=focal_block,
        graph=GraphModel(blocks=blocks, relations=closed_relations),
        next_cursor=next_cursor,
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
      blocks = await uow.blocks.get_many((relation.from_, relation.to_))
      if {block.id for block in blocks} != {relation.from_, relation.to_}:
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
      existing_blocks = await uow.blocks.get_many(seeds)
      existing_seed_ids = {block.id for block in existing_blocks if block.id is not None}
      missing = tuple(seed for seed in seeds if seed not in existing_seed_ids)
      assigned_seeds: set[BlockID] = set()
      explored_blocks = set(existing_seed_ids)
      remaining = max_explored_relations
      proof_relations: list[RelationModel] = []
      components: list[ConnectedSeedComponent] = []
      truncated = False

      for seed in seeds:
        if seed not in existing_seed_ids or seed in assigned_seeds:
          continue

        members = {seed}
        frontier = deque((seed,))
        while frontier and not truncated:
          current = frontier.popleft()
          for endpoint in _ENDPOINTS["both"]:
            cursor: RelationID | None = None
            while not truncated:
              if remaining == 0:
                truncated = True
                break
              requested = min(FRONTIER_QUERY_SIZE, remaining + 1)
              page = await uow.relations.get_endpoint_page(
                (current,),
                endpoint=endpoint,
                contents=relation_contents,
                cursor=cursor,
                limit=requested,
              )
              if len(page) > remaining:
                page = page[:remaining]
                truncated = True
              remaining -= len(page)
              for relation in page:
                neighbor = relation.to_ if endpoint == "from" else relation.from_
                if relation.id is None or neighbor in members:
                  continue
                if (
                  neighbor not in explored_blocks
                  and len(explored_blocks) >= max_explored_blocks
                ):
                  truncated = True
                  break
                members.add(neighbor)
                explored_blocks.add(neighbor)
                frontier.append(neighbor)
                proof_relations.append(relation)
              if truncated or len(page) < requested:
                break
              cursor = typing.cast(RelationID, page[-1].id)

        component_seeds = tuple(seed_id for seed_id in seeds if seed_id in members)
        assigned_seeds.update(component_seeds)
        components.append(
          ConnectedSeedComponent(
            seed_block_ids=component_seeds,
            member_block_ids=tuple(sorted(members)),
          )
        )

      proof_blocks = await uow.blocks.get_many(explored_blocks)
      return ConnectedComponentsResult(
        components=tuple(components),
        proof_graph=GraphModel(
          blocks=proof_blocks,
          relations=tuple(proof_relations),
        ),
        missing_seed_block_ids=missing,
        truncated=truncated,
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
      endpoints = await uow.blocks.get_many((from_block, to_block))
      if {block.id for block in endpoints} != {from_block, to_block}:
        return PathNotFound()
      if from_block == to_block:
        return PathFound(
          graph=GraphModel(blocks=endpoints, relations=()),
          block_path=(from_block,),
          relation_path=(),
        )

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
