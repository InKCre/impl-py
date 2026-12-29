from collections.abc import Awaitable, Callable
from typing import Literal

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.services import get_entity_records
from inkcre_core.business.retrieval import split_ref
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from .decision import (
  DecisionCandidate,
  DecisionInput,
  DecisionNode,
  configured_decision_model,
  decide,
)
from .propagation import Edge, EdgeBatch, WeightedEdges

logger = DiagnosticLogger(__name__)
type DecisionStatus = Literal["rules", "model", "rules_fallback"]


class _Similarity:
  def __init__(self, query: str | None, profile: int | None) -> None:
    self.query = query
    self.profile = profile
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
  def __init__(self, query: str | None, model: int | None) -> None:
    self.query = query
    self.model = model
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
    if self.model is None:
      self.fallback = True
      return {}
    try:
      request = await _decision_input(self.query, node, edges)
    except Exception:
      logger.warning(
        "Retrieval decision candidates unavailable, using rules", exc_info=True
      )
      self.fallback = True
      return {}
    result = await decide(self.model, request)
    if result is None:
      self.fallback = True
      return {}
    self.used = True
    if result.stop:
      return None
    return {split_ref(entry.relation)[1]: entry.weight for entry in result.weights}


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


class SemanticPropagation:
  def __init__(self, similarity: _Similarity, decisions: _ModelDecisions) -> None:
    self._similarity = similarity
    self._decisions = decisions

  @classmethod
  async def create(
    cls, query: str, *, similarity: bool, profile: int | None, use_model: bool
  ) -> "SemanticPropagation":
    model = await configured_decision_model() if use_model else None
    return cls(
      _Similarity(query if similarity else None, profile),
      _ModelDecisions(query if use_model else None, model),
    )

  @property
  def decision(self) -> DecisionStatus:
    return self._decisions.status

  @property
  def deterministic(self) -> bool:
    return not self._decisions.used

  @property
  def similarity_missing(self) -> int | None:
    return self._similarity.missing if self._similarity.query is not None else None

  async def __call__(self, batch: EdgeBatch) -> list[WeightedEdges]:
    transmissions = []
    for node, edges in batch:
      weights = await self._decisions.weights(node, edges)
      if weights is not None:
        transmissions.append((node, edges, weights))
    similarities = await self._similarity.read(
      [edge for _, edges, _ in transmissions for edge in edges]
    )
    return [
      (
        node,
        edges,
        {edge.id: similarities.get(edge.id, 1) * weights.get(edge.id, 1) for edge in edges},
      )
      for node, edges, weights in transmissions
    ]
