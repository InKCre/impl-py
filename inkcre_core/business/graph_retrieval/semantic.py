from collections.abc import Awaitable, Callable

from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from .propagation import EdgeBatch, WeightedEdges

logger = DiagnosticLogger(__name__)


class SemanticPropagation:
  """Use the current relation projections for a single propagation query."""

  def __init__(self, query: str, *, profile: int | None = None) -> None:
    self.query = query
    self.profile = profile
    self.similarity_missing = 0
    self._reader: Callable[[tuple[int, ...]], Awaitable[dict[int, float]]] | None = None
    self._attempted = False
    self._cache: dict[int, float | None] = {}

  async def __call__(self, batch: EdgeBatch) -> list[WeightedEdges]:
    edges = [edge for _, group in batch for edge in group]
    if not edges:
      return [(node, group, {}) for node, group in batch]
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
    factors: dict[int, float] = {}
    for edge in edges:
      similarity = self._cache[edge.id]
      if similarity is None:
        self.similarity_missing += 1
      else:
        factors[edge.id] = (1 + similarity) / 2
    return [(node, group, factors) for node, group in batch]
