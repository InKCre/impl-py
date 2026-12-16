from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import logging
import math
from typing import Literal

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.services import get_entity_records
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.retrieval_program import (
  DecisionStatus,
  ExpandStep,
  MAX_RETRIEVAL_REASONS,
  PropagateStep,
  PropagationReason,
  Reason,
  RetrievalItem,
  SeedReason,
  StepResult,
  StructureReason,
)

from .decision import (
  DecisionCandidate,
  DecisionInput,
  DecisionNode,
  configured_decision_model,
  decide,
)
from .ranking import completed, ranked, split_ref

logger = logging.getLogger(__name__)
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
      blocks = (relation.from_, relation.to_)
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
  step: PropagateStep | ExpandStep,
  limit: int,
  disabled_contents: tuple[str, ...] = (),
) -> tuple[list[tuple[int, list[Edge]]], bool]:
  if not nodes:
    return [], False
  async with graph_uow() as uow:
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


async def expand(step: ExpandStep, seeds: dict[int, float]) -> StepResult:
  scores: dict[int, float] = {}
  reasons: dict[int, list[Reason]] = defaultdict(list)
  batch, limit_reached = await _edges(tuple(seeds), step, step.max_edges)
  for node, edges in batch:
    score = seeds[node]
    for edge in edges:
      if edge.neighbor in seeds:
        continue
      scores[edge.neighbor] = max(scores.get(edge.neighbor, 0), score)
      evidence = reasons[edge.neighbor]
      if len(evidence) < MAX_RETRIEVAL_REASONS:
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


class _Similarity:
  def __init__(self, step: PropagateStep) -> None:
    self.query = step.query if step.similarity else None
    self.profile = step.profile
    self.missing = 0
    self._reader: Callable[[tuple[int, ...]], Awaitable[dict[int, float]]] | None = None
    self._attempted = False
    self._cache: dict[int, float | None] = {}

  async def read(self, edges: list[Edge]) -> dict[int, float]:
    if self.query is None or not edges:
      return {}
    if not self._attempted:
      self._attempted = True
      try:
        self._reader = await SemanticRetrievalManager.relation_similarity_reader(
          self.query, self.profile
        )
      except Exception:
        logger.warning(
          "Relation similarity unavailable, using neutral factor", exc_info=True
        )
    ids = tuple(dict.fromkeys(edge.id for edge in edges if edge.id not in self._cache))
    if ids:
      try:
        available = await self._reader(ids) if self._reader else {}
      except Exception:
        logger.warning(
          "Relation similarities unavailable, using neutral factor", exc_info=True
        )
        available = {}
      self._cache.update((identity, available.get(identity)) for identity in ids)
    factors = {}
    for edge in edges:
      similarity = self._cache[edge.id]
      if similarity is None:
        self.missing += 1
      else:
        factors[edge.id] = (1 + similarity) / 2
    return factors


class _ModelDecisions:
  def __init__(self, step: PropagateStep, model: int | None) -> None:
    self.query = step.query if step.decision == "model" else None
    self.model = model
    self.budget = step.max_model_calls
    self.calls = 0
    self.used = False
    self.fallback = self.query is not None and model is None

  @property
  def status(self) -> DecisionStatus:
    if self.fallback:
      return "rules_fallback"
    return "model" if self.query is not None else "rules"

  async def weights(self, node: int, edges: list[Edge]) -> dict[int, float] | None:
    """None stops this node. An empty mapping applies the neutral model weights."""
    if self.query is None or not edges:
      return {}
    if self.model is None or self.calls >= self.budget:
      self.fallback = True
      return {}
    try:
      request = await _decision_input(self.query, node, edges[:16])
    except Exception:
      logger.warning(
        "Retrieval decision candidates unavailable, using rules", exc_info=True
      )
      self.fallback = True
      return {}
    result = await decide(self.model, request, self._count_dispatch)
    if result is None:
      self.fallback = True
      return {}
    self.used = True
    if result.stop:
      return None
    return {split_ref(entry.relation)[1]: entry.weight for entry in result.weights}

  def _count_dispatch(self) -> None:
    self.calls += 1


async def _decision_input(query: str, node: int, candidates: list[Edge]) -> DecisionInput:
  identities = dict.fromkeys([node, *(edge.neighbor for edge in candidates)])
  blocks, _ = await get_entity_records(identities.keys(), ())
  nodes: dict[int, DecisionNode] = {}
  for identity in identities:
    ref = f"block:{identity}"
    label = await ResolverManager.get(blocks[identity]).get_label()
    nodes[identity] = DecisionNode(entity=ref, label=label or ref)
  return DecisionInput(
    query=query,
    node=nodes[node],
    candidates=[
      DecisionCandidate(
        relation=edge.ref,
        content=edge.content,
        direction=edge.direction,
        neighbor=nodes[edge.neighbor],
      )
      for edge in candidates
    ],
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
    step: PropagateStep,
    node: int,
    edges: list[Edge],
    factors: dict[int, float],
    weights: dict[int, float],
  ) -> None:
    for edge in edges:
      factor = factors.get(edge.id, 1) * weights.get(edge.id, 1)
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

  def items(self, seeds: dict[int, float], step: PropagateStep) -> list[RetrievalItem]:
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


async def propagate(step: PropagateStep, seeds: dict[int, float]) -> StepResult:
  model = await configured_decision_model() if step.decision == "model" else None
  decisions = _ModelDecisions(step, model)
  similarity = _Similarity(step)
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
    transmissions = []
    for node, edges in batch:
      remaining -= len(edges)
      expansions += 1
      weights = await decisions.weights(node, edges)
      if weights is not None:
        transmissions.append((node, edges, weights))
    factors = await similarity.read(
      [edge for _, edges, _ in transmissions for edge in edges]
    )
    for node, edges, weights in transmissions:
      state.transmit(step, node, edges, factors, weights)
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
  elif failed:
    result.status = "failed"
  result.decision = decisions.status
  result.deterministic = not decisions.used
  result.model_calls = decisions.calls
  if step.similarity:
    result.similarity_missing = similarity.missing
  return result
