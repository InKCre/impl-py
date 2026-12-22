from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
import math
from typing import Literal

from inkcre_core.business.info_base.services import get_entity_records
from inkcre_core.business.retrieval import MAX_GRAPH_REASONS, completed, ranked, split_ref
from inkcre_core.persistence.info_base.uow import graph_read_uow
from inkcre_core.schemas.graph_retrieval import ExpansionOptions, PropagationOptions
from inkcre_core.schemas.retrieval import (
  Reason,
  RetrievalItem,
  RetrievalResult,
  PropagationReason,
  SeedReason,
  StructureReason,
)

PATH_TOLERANCE = 1e-15


async def seed_blocks(items: Sequence[RetrievalItem], limit: int) -> dict[int, float]:
  refs = [split_ref(item.entity) for item in items]
  _, relations = await get_entity_records(
    (), {key for kind, key in refs if kind == "relation"}
  )
  seeds: dict[int, float] = {}
  for kind, key in refs:
    if kind == "block":
      blocks = (key,)
    elif (relation := relations.get(key)) is not None:
      blocks = (relation.from_block_id, relation.to_block_id)
    else:
      continue
    for block in blocks:
      if block not in seeds:
        seeds[block] = 1 / (len(seeds) + 1)
        if len(seeds) == limit:
          return seeds
  return seeds


@dataclass(frozen=True)
class Edge:
  id: int
  neighbor: int
  content: str
  direction: Literal["in", "out"]

  @property
  def ref(self) -> str:
    return f"relation:{self.id}"


async def _edges(
  nodes: Sequence[int],
  step: ExpansionOptions,
  limit: int,
  disabled_contents: tuple[str, ...] = (),
) -> tuple[list[tuple[int, list[Edge]]], bool]:
  if not nodes:
    return [], False
  async with graph_read_uow() as uow:
    relations = await uow.relations.read_incident_edges(
      nodes,
      direction=step.direction,
      contents=step.relation_contents,
      disabled_contents=disabled_contents,
      limit=limit + 1,
    )
  # The sentinel's node cannot be expanded in full. Keep only earlier nodes.
  overflow = relations[-1][0] if len(relations) > limit else None
  incident: dict[int, list[Edge]] = defaultdict(list)
  for node, identity, origin, target, content in relations:
    if node == overflow:
      break
    incident[node].append(
      Edge(identity, target, content, "out")
      if origin == node
      else Edge(identity, origin, content, "in")
    )
  batch = []
  for node in nodes:
    if node == overflow:
      break
    batch.append((node, incident[node]))
  return batch, overflow is not None


async def expand(
  step: ExpansionOptions,
  seeds: dict[int, float],
  *,
  filter_frontier: Callable[[EdgeBatch], EdgeBatch] | None = None,
) -> RetrievalResult:
  scores: dict[int, float] = {}
  reasons: dict[int, list[Reason]] = defaultdict(list)
  batch, limit_reached = await _edges(tuple(seeds), step, step.max_edges)
  for node, edges in filter_frontier(batch) if filter_frontier else batch:
    score = seeds[node]
    for edge in edges:
      if edge.neighbor in seeds:
        continue
      scores[edge.neighbor] = max(scores.get(edge.neighbor, 0), score)
      evidence = reasons[edge.neighbor]
      if len(evidence) < MAX_GRAPH_REASONS:
        evidence.append(
          StructureReason(
            source=f"block:{node}", relation=edge.ref, direction=edge.direction
          )
        )
  result = completed(
    ranked(
      RetrievalItem(entity=f"block:{node}", score=score, reasons=reasons[node])
      for node, score in scores.items()
    ),
    step.limit,
  )
  if limit_reached:
    result.status = "limit_reached"
    result.budget = "graph_edges"
  return result


@dataclass(frozen=True)
class Path:
  blocks: tuple[int, ...]
  relations: tuple[int, ...]
  contribution: float

  def through(self, edge: Edge, scale: Callable[[float], float]) -> "Path":
    return Path(
      (*self.blocks, edge.neighbor), (*self.relations, edge.id), scale(self.contribution)
    )

  def reason(self) -> PropagationReason:
    return PropagationReason(
      seed=f"block:{self.blocks[0]}",
      blocks=tuple(f"block:{node}" for node in self.blocks),
      relations=tuple(f"relation:{edge}" for edge in self.relations),
      contribution=self.contribution,
    )


def record_path(paths: list[Path], new: Path) -> None:
  # At a fixed node and depth a common suffix preserves both orderings.
  # Keep alternatives that may win an absolute-tolerance tie after attenuation.
  if any(
    p.contribution >= new.contribution and p.relations <= new.relations for p in paths
  ):
    return
  paths[:] = [
    p for p in paths if p.contribution > new.contribution or p.relations < new.relations
  ]
  paths.append(new)


def best_path(paths: list[Path]) -> Path:
  maximum = max(path.contribution for path in paths)
  return min(
    (path for path in paths if maximum - path.contribution <= PATH_TOLERANCE),
    key=lambda path: (len(path.relations), path.relations),
  )


class _Activation:
  def __init__(self, seeds: dict[int, float]) -> None:
    self.delta = seeds
    self.total = dict(seeds)
    self.paths = {node: [Path((node,), (), score)] for node, score in seeds.items()}
    self.evidence: dict[int, list[Path]] = defaultdict(list)
    self.next_delta: dict[int, float] = defaultdict(float)
    self.next_paths: dict[int, list[Path]] = defaultdict(list)

  def transmit(
    self,
    step: PropagationOptions,
    node: int,
    edges: list[Edge],
    factors: dict[int, float],
  ) -> None:
    for edge in edges:
      factor = factors.get(edge.id, 1)
      if factor == 0:
        continue
      weight = step.relation_weights.get(edge.content, 1)

      def scale(value: float) -> float:
        # Keep the multiplication and division order specified by the contract.
        return value * step.decay * weight * factor / len(edges)

      contribution = scale(self.delta[node])
      if contribution <= 0:
        continue
      self.next_delta[edge.neighbor] += contribution
      for path in self.paths[node]:
        record_path(self.next_paths[edge.neighbor], path.through(edge, scale))

  def advance(self) -> None:
    for node, score in self.next_delta.items():
      total = self.total.get(node, 0) + score
      if not math.isfinite(total):
        raise ArithmeticError("Propagation exceeded finite score range")
      self.total[node] = total
      self.evidence[node].extend(self.next_paths[node])
    self.delta, self.next_delta = self.next_delta, defaultdict(float)
    self.paths, self.next_paths = self.next_paths, defaultdict(list)

  def items(self, seeds: dict[int, float], step: PropagationOptions) -> list[RetrievalItem]:
    ranks = {node: rank for rank, node in enumerate(seeds, 1)}
    items = []
    for node, score in self.total.items():
      if score < step.min_activation or (node in seeds and not step.include_seeds):
        continue
      reasons: list[Reason] = []
      if node in ranks:
        reasons.append(SeedReason(rank=ranks[node]))
      if self.evidence[node]:
        reasons.append(best_path(self.evidence[node]).reason())
      items.append(RetrievalItem(entity=f"block:{node}", score=score, reasons=reasons))
    return ranked(items)[: step.limit]


type EdgeBatch = list[tuple[int, list[Edge]]]
type WeightedEdges = tuple[int, list[Edge], dict[int, float]]
type PropagationStrategy = Callable[[EdgeBatch], Awaitable[list[WeightedEdges]]]


async def propagate(
  step: PropagationOptions,
  seeds: dict[int, float],
  *,
  strategy: PropagationStrategy | None = None,
) -> RetrievalResult:
  turns = propagation_turns(step, seeds)
  try:
    turn = await anext(turns)
    while not isinstance(turn, RetrievalResult):
      transmissions = (
        await strategy(turn) if strategy else [(node, edges, {}) for node, edges in turn]
      )
      turn = await turns.asend(transmissions)
    return turn
  finally:
    await turns.aclose()


async def propagation_turns(
  step: PropagationOptions,
  seeds: dict[int, float],
) -> AsyncGenerator[EdgeBatch | RetrievalResult, list[WeightedEdges]]:
  """Expose each frontier before applying the caller's edge factors."""
  state = _Activation(seeds)
  expansions = 0
  remaining = step.max_edges
  disabled_contents = tuple(
    key for key, weight in step.relation_weights.items() if weight <= 0
  )
  limit_reached = False
  failed = False
  for _ in range(step.depth):
    nodes = sorted(
      node for node, delta in state.delta.items() if delta > step.min_activation
    )
    nodes = nodes[: step.max_expansions - expansions]
    if not nodes:
      break
    batch, limit_reached = await _edges(nodes, step, remaining, disabled_contents)
    remaining -= sum(len(edges) for _, edges in batch)
    expansions += len(batch)
    transmissions = yield batch
    for node, edges, factors in transmissions:
      state.transmit(step, node, edges, factors)
    try:
      state.advance()
    except ArithmeticError:
      failed = True
      break
    if limit_reached or expansions == step.max_expansions:
      break
  items = [] if failed else state.items(seeds, step)
  result = completed(items)
  if limit_reached or expansions == step.max_expansions:
    result.status = "limit_reached"
    result.budget = "graph_edges" if limit_reached else "graph_expansions"
  elif failed:
    result.status = "failed"
  yield result
