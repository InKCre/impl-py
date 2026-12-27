from itertools import batched
import typing

from inkcre_core.utils.pagination import keyset_page
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.persistence.info_base.repository import BlockRepository
from inkcre_core.schemas.graph_navigation_retrieval import (
  DEFAULT_NEIGHBORHOOD_LIMIT,
  MAX_NEIGHBORHOOD_LIMIT,
  DEFAULT_MAX_HOPS,
  DEFAULT_MAX_EXPLORED_BLOCKS,
  DEFAULT_MAX_EXPLORED_RELATIONS,
  BlockNeighborhood,
  ConnectedComponentsResult,
  ConnectedSeedComponent,
  GraphDirection,
  GraphModel,
  GraphPathForm,
  GraphComponentsForm,
  PathFound,
  PathLimitReached,
  PathNotFound,
  PathResult,
  RelationNeighborhood,
)
from inkcre_core.schemas.info_base import row_id
from inkcre_core.schemas.info_base.query import POSTGRES_INT_MIN, POSTGRES_INT_MAX
from inkcre_core.schemas.info_base.block import BlockID, BlockModel
from inkcre_core.schemas.info_base.relation import RelationID, RelationModel

from .traversal import FRONTIER_QUERY_SIZE, ComponentTraversal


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
    self.parents: dict[BlockID, tuple[BlockID, RelationModel] | None] = {root: None}

  async def expand(
    self,
    other: "_Frontier",
    contents: typing.Collection[str],
    uow: GraphUnitOfWork,
    max_explored_blocks: int,
  ) -> BlockID | PathLimitReached | None:
    following: set[BlockID] = set()
    meeting: BlockID | None = None
    explored = self.parents.keys() | other.parents.keys()
    for chunk in batched(self.pending, FRONTIER_QUERY_SIZE):
      for endpoint in self.endpoints:
        # A batch may include already explored neighbors. Only a full budget
        # plus one distinct neighbor guarantees overflow regardless of overlap.
        relations = await uow.relations.get_path_neighbors(
          chunk, endpoint=endpoint, contents=contents, limit=max_explored_blocks + 1
        )
        for relation in relations:
          current, neighbor = relation.from_block_id, relation.to_block_id
          if endpoint == "to":
            current, neighbor = neighbor, current
          if neighbor in self.parents:
            continue
          explored.add(neighbor)
          if len(explored) > max_explored_blocks:
            return PathLimitReached()
          self.parents[neighbor] = (current, relation)
          following.add(neighbor)
          # A previously expanded node on the other side would have reached
          # current already. All first contacts have equal combined depth.
          if meeting is None and neighbor in other.pending:
            meeting = neighbor
    self.pending = following
    return meeting

  def trace(self, current: BlockID) -> tuple[list[BlockID], list[RelationModel]]:
    blocks: list[BlockID] = []
    relations: list[RelationModel] = []
    while parent := self.parents[current]:
      current, relation = parent
      blocks.append(current)
      relations.append(relation)
    return blocks, relations


type NeighborhoodKey = tuple[typing.Literal["block", "relation"], int, RelationID | None]


class Neighborhood[T](typing.NamedTuple):
  blocks: tuple[T, ...]
  relations: tuple[RelationModel, ...]
  next_cursor: RelationID | None


type ReadBlocks[T] = typing.Callable[
  [BlockRepository, typing.Collection[int]], typing.Awaitable[dict[int, T]]
]


async def neighborhoods[T](
  keys: typing.Collection[NeighborhoodKey],
  read_blocks: ReadBlocks[T],
  *,
  direction: GraphDirection = "both",
  contents: typing.Collection[str] = (),
  limit: int = DEFAULT_NEIGHBORHOOD_LIMIT,
) -> dict[NeighborhoodKey, Neighborhood[T]]:
  """Read one-hop pages and close their endpoints using the caller's projection."""
  if not 1 <= limit <= MAX_NEIGHBORHOOD_LIMIT:
    raise ValueError(f"limit must be between 1 and {MAX_NEIGHBORHOOD_LIMIT}")
  async with graph_uow(repeatable_read=True) as uow:
    pages = await uow.relations.get_endpoint_pages(
      ((key, after) for kind, key, after in keys if kind == "block"),
      endpoint="both" if direction == "both" else _ENDPOINTS[direction][0],
      contents=contents,
      limit=limit + 1,
    )
    requested = {key for kind, key, _ in keys if kind == "relation"}
    edges: dict[NeighborhoodKey, tuple[list[RelationModel], RelationID | None]] = {
      ("block", key, after): keyset_page(rows, limit, lambda r: r.id)
      for (key, after), rows in pages.items()
    }
    for identity, row in (await uow.relations.get_many_indexed(requested)).items():
      edges["relation", identity, None] = [row], None
    ids = {key for key, _ in pages}
    for rows, _ in edges.values():
      ids.update(i for r in rows for i in (r.from_block_id, r.to_block_id))
    blocks = await read_blocks(uow.blocks, ids)

  result: dict[NeighborhoodKey, Neighborhood[T]] = {}
  for key, (rows, cursor) in edges.items():
    closed = tuple(r for r in rows if r.from_block_id in blocks and r.to_block_id in blocks)
    kind, focal, _ = key
    members = {i for r in closed for i in (r.from_block_id, r.to_block_id)}
    if kind == "block":
      if focal not in blocks:
        continue
      members.add(focal)
    elif not closed:
      continue
    result[key] = Neighborhood(tuple(blocks[i] for i in members), closed, cursor)
  return result


class FoundPath[T](typing.NamedTuple):
  blocks: tuple[T, ...]
  relations: tuple[RelationModel, ...]
  block_path: tuple[BlockID, ...]

  @property
  def relation_path(self) -> tuple[RelationID, ...]:
    return tuple(map(row_id, self.relations))


async def shortest_path[T](
  query: GraphPathForm, read_blocks: ReadBlocks[T]
) -> FoundPath[T] | PathNotFound | PathLimitReached:
  from_block, to_block = query.from_block_id, query.to_block_id
  async with graph_uow(repeatable_read=True) as uow:
    if from_block == to_block:
      blocks = await read_blocks(uow.blocks, (from_block,))
      if not blocks:
        return PathNotFound()
      return FoundPath(tuple(blocks.values()), (), (from_block,))

    if len(await uow.blocks.existing_ids((from_block, to_block))) != 2:
      return PathNotFound()
    if query.max_explored_blocks < 2:
      return PathLimitReached()
    forward = _Frontier(from_block, query.direction)
    backward = _Frontier(to_block, _REVERSE[query.direction])
    # Each expansion increases the combined depth by exactly one hop.
    for _ in range(query.max_hops):
      side, other = sorted((forward, backward), key=lambda side: len(side.pending))
      meeting = await side.expand(other, query.contents, uow, query.max_explored_blocks)
      if isinstance(meeting, PathLimitReached):
        return meeting
      if meeting is not None:
        before, incoming = forward.trace(meeting)
        after, outgoing = backward.trace(meeting)
        block_path = (*reversed(before), meeting, *after)
        relations = (*reversed(incoming), *outgoing)
        blocks = await read_blocks(uow.blocks, block_path)
        if len(blocks) != len(block_path):
          return PathNotFound()
        return FoundPath(tuple(blocks.values()), relations, block_path)
      if not side.pending:
        return PathNotFound()
    return PathLimitReached()


async def graph_path(body: GraphPathForm) -> PathResult:
  path = await shortest_path(body, BlockRepository.get_many_indexed)
  if not isinstance(path, FoundPath):
    return path
  return PathFound(
    graph=GraphModel(blocks=path.blocks, relations=path.relations),
    block_path=path.block_path,
    relation_path=path.relation_path,
  )


async def graph_components(body: GraphComponentsForm) -> ConnectedComponentsResult:
  return await GraphNavigationRetrievalManager.get_connected_components(
    body.seed_block_ids,
    contents=body.contents,
    max_explored_blocks=body.max_explored_blocks,
    max_explored_relations=body.max_explored_relations,
  )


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
    # Only the ordering against a signed relation ID matters, even for large cursors.
    if cursor is not None:
      cursor = min(max(cursor, POSTGRES_INT_MIN), POSTGRES_INT_MAX + 1)
    key: NeighborhoodKey = ("block", focal_block, cursor)
    pages = await neighborhoods(
      [key],
      BlockRepository.get_many_indexed,
      direction=direction,
      contents=contents,
      limit=limit,
    )
    if page := pages.get(key):
      return BlockNeighborhood(
        focal_block=focal_block,
        graph=GraphModel(blocks=page.blocks, relations=page.relations),
        next_cursor=page.next_cursor,
      )

  @classmethod
  async def get_relation_neighborhood(
    cls,
    focal_relation: RelationID,
  ) -> RelationNeighborhood | None:
    key: NeighborhoodKey = ("relation", focal_relation, None)
    pages = await neighborhoods([key], BlockRepository.get_many_indexed)
    if page := pages.get(key):
      return RelationNeighborhood(
        focal_relation=focal_relation,
        graph=GraphModel(blocks=page.blocks, relations=page.relations),
      )

  @classmethod
  async def get_connected_components(
    cls,
    seed_block_ids: typing.Collection[BlockID],
    *,
    contents: typing.Collection[str],
    max_explored_blocks: int = DEFAULT_MAX_EXPLORED_BLOCKS,
    max_explored_relations: int = DEFAULT_MAX_EXPLORED_RELATIONS,
    include_non_tree_edges: bool = False,
  ) -> ConnectedComponentsResult:
    """Partition seeds by reachability. Lineage also needs cycles and parallel edges."""
    seeds = tuple(dict.fromkeys(seed_block_ids))
    relation_contents = tuple(dict.fromkeys(contents))
    if not relation_contents:
      raise ValueError("contents must not be empty")
    if max_explored_blocks < 1 or max_explored_relations < 1:
      raise ValueError("exploration bounds must be positive")
    if len(seeds) > max_explored_blocks:
      raise ValueError("seed blocks exceed max_explored_blocks")
    async with graph_uow(repeatable_read=True) as uow:
      reserved = await uow.blocks.existing_ids(seeds)
      missing = tuple(seed for seed in seeds if seed not in reserved)
      order = {seed: i for i, seed in enumerate(seeds)}
      pending = reserved.copy()
      traversal = ComponentTraversal(
        explored_blocks=reserved,
        max_explored_blocks=max_explored_blocks,
        remaining_relations=max_explored_relations,
      )
      proof_relations: list[RelationModel] = []
      components: list[ConnectedSeedComponent] = []

      for roots in batched((s for s in seeds if s in pending), FRONTIER_QUERY_SIZE):
        await traversal.prefetch(roots, uow, relation_contents)
        for seed in roots:
          if seed not in pending:
            continue
          members, tree = await traversal.walk(
            seed,
            uow,
            contents=relation_contents,
            include_non_tree_edges=include_non_tree_edges,
          )
          proof_relations.extend(tree)
          components.append(
            ConnectedSeedComponent(
              seed_block_ids=tuple(sorted(members & pending, key=order.__getitem__)),
              member_block_ids=tuple(sorted(members)),
            )
          )
          pending.difference_update(members)

      proof_blocks = await uow.blocks.get_many(traversal.explored_blocks)
      return ConnectedComponentsResult(
        components=tuple(components),
        proof_graph=GraphModel(
          blocks=proof_blocks,
          relations=tuple(proof_relations),
        ),
        missing_seed_block_ids=missing,
        truncated=traversal.truncated,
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
    request = GraphPathForm(
      from_block_id=from_block,
      to_block_id=to_block,
      direction=direction,
      contents=tuple(contents),
      max_hops=max_hops,
      max_explored_blocks=max_explored_blocks,
    )
    return await graph_path(request)
