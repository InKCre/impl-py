"""Fuse full feature rankings before pagination. Hydrate only the winning ids."""

import sqlalchemy as sa
from sqlmodel import col

from inkcre_core.persistence.lexical_retrieval.repository import LexicalRepository
from inkcre_core.persistence.semantic_retrieval.media import MediaRepository
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.semantic_retrieval.repository import (
  SemanticRetrievalRepository,
)
from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.feature_retrieval import RRF_K, FeatureQuery
from inkcre_core.schemas.semantic_retrieval import QueryEmbedding
from inkcre_core.schemas.info_base.relation import RelationModel


def _weight(rank):
  return sa.func.coalesce(sa.literal(1.0, type_=sa.Float) / (RRF_K + rank), 0.0)


class FeatureRepository(Repository):
  async def media_page(self, request: FeatureQuery, prepared, *, rules):
    """Merge per-feature evidence before joining optional lexical previews."""
    media = MediaRepository.candidates(
      request, prepared.profile, prepared.block, prepared.signals, request.min_score
    )
    rank = (
      sa.func.row_number()
      .over(partition_by=media.c.mode, order_by=(media.c.best.desc(), media.c.target))
      .label("rank")
    )
    ranked = sa.select(media, rank).subquery()
    scores = (
      sa.select(
        ranked.c.target,
        sa.func.sum(_weight(ranked.c.rank)).label("score"),
        sa.func.jsonb_agg(
          sa.func.jsonb_build_object(
            sa.literal("rank"), ranked.c.rank, sa.literal("samples"), ranked.c.samples
          )
        ).label("media_hits"),
      )
      .group_by(ranked.c.target)
      .subquery()
    )
    window = request.window
    if "lexical" not in request.features:
      query = (
        sa.select(BlockModel, scores.c.media_hits, scores.c.score)
        .join(scores, col(BlockModel.id) == scores.c.target)
        .order_by(scores.c.score.desc(), scores.c.target)
        .offset(window.offset)
        .limit(window.fetch_size)
      )
    else:
      lexical = LexicalRepository(self._session)
      items = lexical.target_items(request.text, rules, request.filters)
      targets = lexical.target_order(items).subquery()
      words = sa.select(
        targets, sa.func.row_number().over(order_by=targets.c.best).label("text_rank")
      ).subquery()
      target = sa.func.coalesce(words.c.target, scores.c.target)
      score = _weight(words.c.text_rank) + sa.func.coalesce(scores.c.score, 0.0)
      page = (
        sa.select(
          target.label("target"),
          words.c.matches_total,
          words.c.text_rank,
          scores.c.media_hits,
          score.label("score"),
        )
        .select_from(words)
        .join(scores, words.c.target == scores.c.target, full=True)
        .order_by(score.desc(), target)
        .offset(window.offset)
        .limit(window.fetch_size)
        .subquery()
      )
      query, order = lexical.target_details(
        items, page, compact=True, matches_limit=request.matches_limit, rank_evidence=True
      )
      query = query.add_columns(page.c.media_hits, page.c.score, page.c.text_rank).order_by(
        page.c.score.desc(), page.c.target, *order
      )
    return (await self._session.execute(query)).all()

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
    items = lexical.target_items(request.text, rules, request.filters)
    targets = lexical.target_order(items).subquery()
    text = sa.select(
      targets,
      sa.func.row_number().over(order_by=targets.c.best).label("text_rank"),
    ).subquery()

    semantic = SemanticRetrievalRepository(self._session, excluded_resolvers)
    candidates = semantic.candidates(
      profile,
      vector,
      request.vector_options(),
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

    score = _weight(text.c.text_rank) + _weight(vectors.c.vector_rank)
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
