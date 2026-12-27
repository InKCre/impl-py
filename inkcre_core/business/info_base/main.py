from __future__ import annotations

import asyncio
import typing
from dataclasses import dataclass

from inkcre_core.business.info_base.services import BlockService, get_entity_records
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.main import (
  GraphBlockForm,
  GraphForm,
  GraphRelationForm,
  StarsGraphForm,
)
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.lexical_retrieval import LexicalRetrievalResult
from inkcre_core.schemas.pagination import DEFAULT_SEARCH_LIMIT
from inkcre_core.schemas.semantic_retrieval import (
  SemanticRetrievalResult,
  VectorRetrievalOptions,
)

RetrievalMode = typing.Literal["lexical", "semantic"]
type RetrievalResult = LexicalRetrievalResult | SemanticRetrievalResult


@dataclass(frozen=True)
class RetrievalBranch:
  result: RetrievalResult | None = None
  error: BaseException | None = None


class InfoBaseManager:
  """Own graph commands and use cases that span info-base read capabilities."""

  @classmethod
  async def retrieve(
    cls,
    query: str,
    mode: typing.Literal["lexical", "semantic", "hybrid"] = "hybrid",
    limit: int = DEFAULT_SEARCH_LIMIT,
    *,
    cursors: typing.Mapping[RetrievalMode, str] | None = None,
  ) -> dict[str, RetrievalBranch]:
    """Run selected retrieval owners independently without merging their ranking."""
    from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager

    available: tuple[RetrievalMode, ...] = ("lexical", "semantic")
    modes = tuple(key for key in available if mode in ("hybrid", key))
    positions = cursors or {}
    if positions.keys() - set(modes):
      raise ValueError("Cursor keys must match the selected retrieval modes")
    results = await cls.retrieve_modes(
      query,
      modes,
      limit,
      lexical=lambda: LexicalRetrievalManager.retrieve_local(
        query, limit, cursor=positions.get("lexical")
      ),
      semantic_cursor=positions.get("semantic"),
    )
    return {
      name: RetrievalBranch(error=value)
      if isinstance(value, BaseException)
      else RetrievalBranch(result=value)
      for name, value in results.items()
    }

  @staticmethod
  async def retrieve_modes[L](  # noqa: PLR0913
    query: str,
    modes: typing.Iterable[RetrievalMode],
    limit: int,
    *,
    lexical: typing.Callable[[], typing.Awaitable[L]],
    filters: BlockQueryFilters | None = None,
    semantic_cursor: str | None = None,
  ) -> dict[RetrievalMode, L | SemanticRetrievalResult | BaseException]:
    """Run each local ranking once, preserving request order and partial failures."""
    from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager

    async def run(mode: RetrievalMode) -> L | SemanticRetrievalResult:
      if mode == "lexical":
        return await lexical()
      return await SemanticRetrievalManager.retrieve(
        query,
        options=VectorRetrievalOptions(limit=limit, filters=filters),
        cursor=semantic_cursor,
      )

    ordered = tuple(dict.fromkeys(modes))
    results = await asyncio.gather(*(run(mode) for mode in ordered), return_exceptions=True)
    return dict(zip(ordered, results, strict=True))

  @classmethod
  async def get_entities(
    cls,
    entities: typing.Collection[tuple[typing.Literal["block", "relation"], int]],
    *,
    random_count: int = 1,
  ) -> tuple[BlockModel | RelationModel | None, ...]:
    """Read ordered persisted entities, or random Blocks when selection is empty."""
    if not entities:
      return await BlockService.get_random_many(random_count)
    blocks, relations = await get_entity_records(
      tuple(identity for kind, identity in entities if kind == "block"),
      tuple(identity for kind, identity in entities if kind == "relation"),
    )
    return tuple(
      blocks.get(identity) if kind == "block" else relations.get(identity)
      for kind, identity in entities
    )

  @classmethod
  def normalize_graph(
    cls,
    stars: StarsGraphForm,
    id_start: int = -1,
  ) -> GraphForm:
    """Flatten recursive authoring while allocating deterministic negative IDs."""
    if id_start >= 0:
      raise ValueError("id_start must be negative")

    next_id = id_start
    blocks: list[GraphBlockForm] = []
    relations: list[GraphRelationForm] = []

    def visit(star: StarsGraphForm) -> int:
      nonlocal next_id
      block_id = next_id
      next_id -= 1
      blocks.append(GraphBlockForm.model_validate(star.block, update={"id": block_id}))

      for arc in star.out_arcs:
        to_id = visit(arc.to_graph)
        relations.append(
          GraphRelationForm.model_validate(
            arc.relation,
            update={"from_": block_id, "to_": to_id},
          )
        )
      for arc in star.in_arcs:
        from_id = visit(arc.from_graph)
        relations.append(
          GraphRelationForm.model_validate(
            arc.relation,
            update={"from_": from_id, "to_": block_id},
          )
        )
      return block_id

    visit(stars)
    return GraphForm(blocks=tuple(blocks), relations=tuple(relations))
