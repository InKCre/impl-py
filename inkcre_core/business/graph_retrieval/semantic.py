from collections.abc import Awaitable, Callable
import json
from typing import Literal

from inkcre_core.business.info_base.labels import read_labels
from inkcre_core.business.info_base.services import get_entity_records
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from .decision import configured_decision_model, judge_candidates
from .propagation import Edge, EdgeBatch, WeightedEdges

logger = DiagnosticLogger(__name__)


_WEIGHTS = {"skip": 0.0, "weak": 0.5, "follow": 1.0}


async def _judge_edges(
  model: int, query: str, node: int, edges: list[Edge]
) -> dict[int, float]:
  ids = {node, *(edge.neighbor for edge in edges)}
  blocks, _ = await get_entity_records(ids, ())
  titles = await read_labels((blocks[key] for key in ids), required=True)
  labels = {key: f"block:{key} {titles.get(key) or ''}".strip() for key in ids}
  question = (
    "How helpful is following each edge from this node for the query? "
    "Choose skip for all edges to stop. "
    + json.dumps({"query": query, "node": labels[node]}, ensure_ascii=False)
  )
  candidates = [
    (edge.ref, f"{edge.direction} {edge.content} · {labels[edge.neighbor]}")
    for edge in edges
  ]
  answers = await judge_candidates(model, question, candidates, list(_WEIGHTS))
  return {edge.id: _WEIGHTS[answer] for edge, answer in zip(edges, answers, strict=True)}


class SemanticPropagation:
  """Track projection gaps and decision fallback for one graph query."""

  def __init__(self, query: str, *, profile: int | None = None) -> None:
    self.query = query
    self.profile = profile
    self.similarity_missing: int | None = 0
    self.decision: Literal["rules", "model", "rules_fallback"] = "rules"
    self.deterministic = True
    self._model: int | None = None
    self._reader: Callable[[tuple[int, ...]], Awaitable[dict[int, float]]] | None = None
    self._attempted = False
    self._cache: dict[int, float | None] = {}

  @classmethod
  async def create(
    cls, query: str, *, similarity: bool, profile: int | None, use_model: bool
  ) -> "SemanticPropagation":
    strategy = cls(query, profile=profile)
    if not similarity:
      strategy.similarity_missing = None
    if use_model:
      try:
        strategy._model = await configured_decision_model()
      except ValueError:
        logger.warning("Retrieval decision configuration unavailable", exc_info=True)
      strategy.decision = "model" if strategy._model is not None else "rules_fallback"
    return strategy

  async def __call__(self, batch: EdgeBatch) -> list[WeightedEdges]:
    result: list[WeightedEdges] = []
    for node, edges in batch:
      weights: dict[int, float] = {}
      if self._model is not None and edges:
        try:
          weights = await _judge_edges(self._model, self.query, node, edges)
          self.deterministic = False
          if not any(weights.values()):
            continue
        except Exception:
          logger.warning("Retrieval judgment unavailable, using rules", exc_info=True)
          self.decision = "rules_fallback"
      result.append((node, edges, weights))

    edges = [edge for _, group, _ in result for edge in group]
    if self.similarity_missing is None or not edges:
      return result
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
    for _, group, factors in result:
      for edge in group:
        similarity = self._cache[edge.id]
        if similarity is None:
          self.similarity_missing += 1
        else:
          factors[edge.id] = factors.get(edge.id, 1) * (1 + similarity) / 2
    return result
