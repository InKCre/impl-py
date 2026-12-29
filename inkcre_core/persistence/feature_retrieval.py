"""Page the union of two global rankings, hydrating only the winning ids."""

import sqlalchemy as sa
from sqlmodel import col

from inkcre_core.persistence.lexical_retrieval.repository import LexicalRepository
from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.semantic_retrieval.repository import (
  SemanticRetrievalRepository,
)
from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.feature_retrieval import RRF_K, FeatureQuery
from inkcre_core.schemas.semantic_retrieval import QueryEmbedding
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.semantic_retrieval import VectorRetrievalOptions


class FeatureRepository(Repository):
  async def fused_page(
    self,
    request: FeatureQuery,
    profile: EmbeddingProfileModel,
    vector: QueryEmbedding,
    *,
    rules,
    excluded_resolvers,
  ):
    lexical = LexicalRepository(self._session)
    items = lexical.target_items(request.query, rules, request.filters)
    targets = lexical.target_order(items).subquery()
    text = sa.select(
      targets,
      sa.func.row_number().over(order_by=targets.c.best).label("text_rank"),
    ).subquery()

    semantic = SemanticRetrievalRepository(self._session, excluded_resolvers)
    candidates = semantic.candidates(
      profile,
      vector,
      VectorRetrievalOptions(filters=request.filters),
      rules=rules,
    )
    assert candidates is not None  # Feature queries always include Blocks.
    vectors = sa.select(
      candidates,
      sa.func.row_number().over(order_by=semantic.order(candidates)).label("vector_rank"),
    ).subquery()

    # RRF must use ranks before OFFSET/LIMIT. Fusing separately paged inputs can
    # repeat one entity on both pages and permanently lose the displaced hit.
    target = sa.func.coalesce(text.c.target, vectors.c.block_id)

    def weight(rank):
      return sa.func.coalesce(sa.literal(1.0, type_=sa.Float) / (RRF_K + rank), 0.0)

    score = weight(text.c.text_rank) + weight(vectors.c.vector_rank)
    window = request.window
    page = (
      sa.select(
        target.label("target"),
        text.c.matches_total,
        text.c.text_rank,
        vectors.c.relation_id,
        vectors.c.vector_rank,
        vectors.c.distance,
        score.label("rrf"),
        *(
          [vectors.c.source_id, vectors.c.start_offset, vectors.c.end_offset]
          if profile.segmented
          else []
        ),
      )
      .select_from(text)
      .join(vectors, text.c.target == vectors.c.block_id, full=True)
      .order_by(score.desc(), target.nulls_last(), vectors.c.relation_id)
      .offset(window.offset)
      .limit(window.fetch_size)
      .subquery()
    )
    query, evidence_order = lexical.target_details(
      items, page, compact=True, matches_limit=request.matches_limit, rank_evidence=True
    )
    query = (
      query.add_columns(
        page.c.text_rank,
        page.c.vector_rank,
        page.c.distance,
        page.c.rrf,
        *(
          [page.c.source_id, page.c.start_offset, page.c.end_offset]
          if profile.segmented
          else []
        ),
        sa.select(items.c.id).exists().label("has_text"),
        RelationModel,
      )
      .outerjoin(RelationModel, col(RelationModel.id) == page.c.relation_id)
      .order_by(
        page.c.rrf.desc(), page.c.target.nulls_last(), page.c.relation_id, *evidence_order
      )
    )
    return (await self._session.execute(query)).all()


feature_read_uow = statement_unit_of_work(FeatureRepository)
