from typing import Protocol, cast

import sqlalchemy
from pgvector.sqlalchemy import VECTOR
import sqlalchemy.orm
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
import sqlmodel
from sqlmodel import col

from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.lexical_retrieval.repository import LexicalRepository
from inkcre_core.schemas.semantic_retrieval import PassageEvidence, QueryEmbedding
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockModel, ResolverType
from inkcre_core.schemas.info_base.main import Vector
from inkcre_core.persistence.info_base.filters import block_predicates
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.pagination import RankWindow
from inkcre_core.schemas.semantic_retrieval import VectorRetrievalOptions

from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  EmbeddingProfileID,
  EmbeddingProfileModel,
  BlockEmbeddingModel,
  RelationEmbeddingModel,
)


class _VectorColumn(Protocol):
  """pgvector adds this comparator to mapped embedding columns."""

  def cosine_distance(
    self, vector: Vector | sqlalchemy.BindParameter
  ) -> sqlalchemy.ColumnElement[float]: ...


type ProfileExecutionRecords = tuple[
  EmbeddingProfileModel | None, AIModelModel | None, AIProviderModel | None
]


def _passage_distance(column, vectors):
  sa = sqlalchemy
  # halfvec <=> vector implicitly rounds the query to half precision.
  # Keep scoring in float32 on either physical storage layout.
  embedding = sa.cast(column, VECTOR())
  distances = [
    embedding.op("<=>", return_type=sa.Float)(sa.bindparam(f"q{i}", v, type_=VECTOR()))
    for i, v in enumerate(vectors)
  ]
  return (distances[0] if len(distances) == 1 else sa.func.least(*distances)).label(
    "distance"
  )


class SemanticRetrievalRepository(Repository):
  def __init__(
    self, session: AsyncSession, excluded_resolvers: tuple[ResolverType, ...] = ()
  ) -> None:
    super().__init__(session)
    self._excluded_resolvers = excluded_resolvers

  def _vector_eligible(self, *blocks):
    return [
      col(block.resolver).not_in(self._excluded_resolvers)
      for block in blocks
      if self._excluded_resolvers
    ]

  async def configured_profile(
    self, key: str
  ) -> tuple[DeploymentConfigModel | None, ProfileExecutionRecords]:
    config = DeploymentConfigModel
    profile = EmbeddingProfileModel
    statement = (
      sqlmodel.select(config, profile, AIModelModel, AIProviderModel)
      .outerjoin(
        profile,
        sqlalchemy.cast(col(profile.id), sqlalchemy.Text)
        == col(config.value)["default_profile"].as_string(),
      )
      .outerjoin(AIModelModel, col(AIModelModel.id) == col(profile.ai_model))
      .outerjoin(AIProviderModel, col(AIProviderModel.id) == col(AIModelModel.provider))
      .where(col(config.key) == key)
    )
    row = (await self._session.execute(statement)).one_or_none()
    return (row[0], (row[1], row[2], row[3])) if row else (None, (None, None, None))

  async def profile_execution_records(
    self, profile_id: EmbeddingProfileID
  ) -> ProfileExecutionRecords:
    profile = EmbeddingProfileModel
    statement = (
      sqlmodel.select(profile, AIModelModel, AIProviderModel)
      .outerjoin(AIModelModel, col(AIModelModel.id) == col(profile.ai_model))
      .outerjoin(AIProviderModel, col(AIProviderModel.id) == col(AIModelModel.provider))
      .where(col(profile.id) == profile_id)
    )
    row = (await self._session.execute(statement)).one_or_none()
    return (row[0], row[1], row[2]) if row else (None, None, None)

  async def get_profile(
    self, profile_id: EmbeddingProfileID
  ) -> EmbeddingProfileModel | None:
    return await self._session.get(EmbeddingProfileModel, profile_id)

  async def list_profiles(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[EmbeddingProfileModel], int | None]:
    return await self._page(EmbeddingProfileModel, lambda row: row.id, limit, cursor)

  async def candidate_blocks(
    self,
    profile_id: int,
    cursor: int,
    page_size: int,
    *,
    selected: tuple[int, ...] | None = None,
  ):
    statement = (
      sqlmodel.select(BlockModel, BlockEmbeddingModel)
      .outerjoin(
        BlockEmbeddingModel,
        sqlalchemy.and_(
          col(BlockEmbeddingModel.profile) == profile_id,
          col(BlockEmbeddingModel.block) == col(BlockModel.id),
        ),
      )
      .where(col(BlockModel.id) > cursor, *self._vector_eligible(BlockModel))
      .order_by(col(BlockModel.id))
      .limit(page_size)
    )
    if selected is not None:
      statement = statement.where(col(BlockModel.id).in_(selected))
    return (await self._session.execute(statement)).all()

  async def lock_selected(
    self, profile: EmbeddingProfileModel, blocks: list[BlockModel]
  ) -> bool:
    # A late provider response must not make an older projection look current.
    version = await self._session.scalar(
      sqlalchemy.select(col(EmbeddingProfileModel.updated_at))
      .where(col(EmbeddingProfileModel.id) == profile.id)
      .with_for_update(read=True)
    )
    expected = {block.id: block.updated_at for block in blocks}
    statement = (
      sqlalchemy.select(col(BlockModel.id), col(BlockModel.updated_at))
      .where(col(BlockModel.id).in_(expected.keys()))
      .order_by(col(BlockModel.id))
      .with_for_update(read=True)
    )
    actual = {key: value for key, value in await self._session.execute(statement)}
    return version == profile.updated_at and actual == expected

  async def candidate_relations(self, profile_id: int, cursor: int, page_size: int):
    from_block = sqlalchemy.orm.aliased(BlockModel)
    to_block = sqlalchemy.orm.aliased(BlockModel)
    statement = (
      sqlmodel.select(
        RelationModel,
        RelationEmbeddingModel,
        from_block.updated_at,
        to_block.updated_at,
      )
      .outerjoin(
        RelationEmbeddingModel,
        sqlalchemy.and_(
          col(RelationEmbeddingModel.profile) == profile_id,
          col(RelationEmbeddingModel.relation) == col(RelationModel.id),
        ),
      )
      .join(from_block, col(from_block.id) == col(RelationModel.from_))
      .join(to_block, col(to_block.id) == col(RelationModel.to_))
      .where(col(RelationModel.id) > cursor, *self._vector_eligible(from_block, to_block))
      .order_by(col(RelationModel.id))
      .limit(page_size)
    )
    return (await self._session.execute(statement)).all()

  def _block_matches(
    self,
    profile: EmbeddingProfileModel,
    query_vector: Vector | sqlalchemy.BindParameter,
    options: VectorRetrievalOptions,
  ):
    embedding = col(BlockEmbeddingModel.embedding)
    distance = (
      cast(_VectorColumn, embedding).cosine_distance(query_vector).label("distance")
    )
    statement = (
      sqlmodel.select(BlockModel, distance)
      .join(BlockEmbeddingModel, col(BlockEmbeddingModel.block) == col(BlockModel.id))
      .where(
        *block_predicates(options.filters),
        *self._vector_eligible(BlockModel),
        col(BlockEmbeddingModel.profile) == profile.id,
        col(BlockEmbeddingModel.updated_at) >= profile.updated_at,
        col(BlockEmbeddingModel.updated_at) >= col(BlockModel.updated_at),
        sqlalchemy.func.vector_dims(embedding) == profile.dimensions,
        sqlalchemy.func.vector_norm(embedding) > 0,
      )
    )
    if options.min_score is not None:
      statement = statement.where(distance <= 1 - options.min_score)
    return statement, distance

  def _fresh_relation_distances(
    self, profile: EmbeddingProfileModel, query_vector: Vector | sqlalchemy.BindParameter
  ):
    from_block = sqlalchemy.orm.aliased(BlockModel)
    to_block = sqlalchemy.orm.aliased(BlockModel)
    embedding = col(RelationEmbeddingModel.embedding)
    distance = (
      cast(_VectorColumn, embedding).cosine_distance(query_vector).label("distance")
    )
    statement = (
      sqlmodel.select(RelationModel, distance)
      .join(
        RelationEmbeddingModel,
        col(RelationEmbeddingModel.relation) == col(RelationModel.id),
      )
      .join(from_block, col(from_block.id) == col(RelationModel.from_))
      .join(to_block, col(to_block.id) == col(RelationModel.to_))
      .where(
        *self._vector_eligible(from_block, to_block),
        col(RelationEmbeddingModel.profile) == profile.id,
        col(RelationEmbeddingModel.updated_at) >= profile.updated_at,
        col(RelationEmbeddingModel.updated_at) >= col(RelationModel.updated_at),
        col(RelationEmbeddingModel.updated_at) >= col(from_block.updated_at),
        col(RelationEmbeddingModel.updated_at) >= col(to_block.updated_at),
        sqlalchemy.func.vector_dims(embedding) == profile.dimensions,
        sqlalchemy.func.vector_norm(embedding) > 0,
      )
    )
    return statement, distance

  def _relation_matches(
    self,
    profile: EmbeddingProfileModel,
    query_vector: Vector | sqlalchemy.BindParameter,
    options: VectorRetrievalOptions,
  ):
    statement, distance = self._fresh_relation_distances(profile, query_vector)
    if options.min_score is not None:
      statement = statement.where(distance <= 1 - options.min_score)
    return statement, distance

  async def has_ready_passages(self, profile: EmbeddingProfileID) -> bool:
    return bool(
      await self._session.scalar(
        sqlalchemy.text("""
      SELECT EXISTS (
        SELECT FROM inkcre_internal.semantic_index_targets
        WHERE profile = :profile AND due_at IS NULL AND reason IS NULL
      )
      """),
        {"profile": profile},
      )
    )

  def _passage_candidates(self, profile, vectors, options, rules, relation_ids=None):
    sa = sqlalchemy
    targets = sa.table(
      "semantic_index_targets",
      *(sa.column(n) for n in ("id", "profile", "block", "relation", "due_at", "reason")),
      schema="inkcre_internal",
    )
    segments = sa.table(
      "semantic_segments",
      sa.column("embedding", VECTOR()),
      sa.column("target"),
      sa.column("start_offset"),
      sa.column("end_offset"),
      schema="inkcre_internal",
    )
    t, s = targets.c, segments.c
    distance = _passage_distance(s.embedding, vectors)
    base = (
      sa.select(t.block, t.relation, distance, s.start_offset, s.end_offset)
      .select_from(targets)
      .join(segments, s.target == t.id)
      .where(
        t.profile == profile.id,
        t.due_at.is_(None),
        t.reason.is_(None),
        sa.func.vector_dims(s.embedding) == profile.dimensions,
      )
    )
    if options.min_score is not None:
      base = base.where(distance <= 1 - options.min_score)
    branches = []
    null = sa.cast(sa.null(), sa.Integer)
    if "block" in options.entity_types:
      hit = (
        base.join(BlockModel, col(BlockModel.id) == t.block)
        .where(*block_predicates(options.filters), *self._vector_eligible(BlockModel))
        .with_only_columns(
          t.block.label("id"),
          col(BlockModel.resolver).label("kind"),
          distance,
          s.start_offset,
          s.end_offset,
        )
        .distinct(t.block)
        .order_by(t.block, distance, s.start_offset)
        .cte("passage_hits")
      )
      owned = LexicalRepository.owned_items(hit, rules, options.filters, "passage_owners").c
      # Collapse representations before RRF, the global limit and pagination.
      branches.append(
        sa.select(
          owned.target.label("block_id"),
          null.label("relation_id"),
          owned.distance,
          owned.id.label("source_id"),
          owned.start_offset,
          owned.end_offset,
        )
        .join_from(owned.target.table, BlockModel, col(BlockModel.id) == owned.target)
        .where(*self._vector_eligible(BlockModel))
        .distinct(owned.target)
        .order_by(owned.target, owned.distance, owned.priority, owned.id)
      )
    if "relation" in options.entity_types and not (
      options.filters and options.filters.has_conditions
    ):
      left, right = sa.orm.aliased(BlockModel), sa.orm.aliased(BlockModel)
      edges = (
        base.join(RelationModel, col(RelationModel.id) == t.relation)
        .join(left, col(left.id) == col(RelationModel.from_))
        .join(right, col(right.id) == col(RelationModel.to_))
        .where(*self._vector_eligible(left, right))
        .with_only_columns(
          null.label("block_id"),
          t.relation.label("relation_id"),
          distance,
          t.relation.label("source_id"),
          s.start_offset,
          s.end_offset,
        )
        .distinct(t.relation)
        .order_by(t.relation, distance, s.start_offset)
      )
      if relation_ids is not None:
        edges = edges.where(t.relation.in_(relation_ids))
      branches.append(edges)
    if not branches:
      return None
    return (branches[0] if len(branches) == 1 else sa.union_all(*branches)).subquery()

  def candidates(
    self,
    profile: EmbeddingProfileModel,
    query_vector: QueryEmbedding,
    options: VectorRetrievalOptions,
    *,
    per_type_limit: int | None = None,
    rules=None,
  ):
    """Keep ids and distances until after the global Block/Relation page is selected."""
    if profile.segmented:
      return self._passage_candidates(
        profile, (query_vector.first, *query_vector.rest), options, rules or {}
      )
    vector = sqlalchemy.bindparam("query_vector", query_vector.first, type_=VECTOR())
    branches = []
    if "block" in options.entity_types:
      blocks, distance = self._block_matches(profile, vector, options)
      hits = blocks.with_only_columns(
        col(BlockModel.id).label("block_id"),
        sqlalchemy.cast(sqlalchemy.null(), sqlalchemy.Integer).label("relation_id"),
        distance,
      )
      if per_type_limit is not None:
        hits = hits.order_by(distance, col(BlockModel.id)).limit(per_type_limit)
      branches.append(hits)
    if "relation" in options.entity_types and not (
      options.filters is not None and options.filters.has_conditions
    ):
      relations, distance = self._relation_matches(profile, vector, options)
      hits = relations.with_only_columns(
        sqlalchemy.cast(sqlalchemy.null(), sqlalchemy.Integer).label("block_id"),
        col(RelationModel.id).label("relation_id"),
        distance,
      )
      if per_type_limit is not None:
        hits = hits.order_by(distance, col(RelationModel.id)).limit(per_type_limit)
      branches.append(hits)
    if not branches:
      return None
    return (
      branches[0] if len(branches) == 1 else sqlalchemy.union_all(*branches)
    ).subquery()

  @staticmethod
  def order(hits):
    return (hits.c.distance, hits.c.block_id.nulls_last(), hits.c.relation_id)

  async def retrieve_matches(
    self,
    profile: EmbeddingProfileModel,
    query_vector: QueryEmbedding,
    options: VectorRetrievalOptions,
    *,
    window: RankWindow,
    rules=None,
  ) -> list[tuple[BlockModel | RelationModel, float, PassageEvidence | None]]:
    hits = self.candidates(
      profile,
      query_vector,
      options,
      per_type_limit=window.offset + window.fetch_size,
      rules=rules,
    )
    if hits is None:
      return []
    page = (
      sqlalchemy.select(hits)
      .order_by(*self.order(hits))
      .offset(window.offset)
      .limit(window.fetch_size)
      .subquery()
    )
    statement = (
      sqlmodel.select(BlockModel, RelationModel, page.c.distance)
      .select_from(page)
      .outerjoin(BlockModel, col(BlockModel.id) == page.c.block_id)
      .outerjoin(RelationModel, col(RelationModel.id) == page.c.relation_id)
      .order_by(*self.order(page))
    )
    if profile.segmented:
      statement = statement.add_columns(
        page.c.source_id, page.c.start_offset, page.c.end_offset
      )
    return [
      (
        row[0] if row[0] is not None else row[1],
        row[2],
        PassageEvidence(source=row[3], start=row[4], end=row[5])
        if profile.segmented
        else None,
      )
      for row in await self._session.execute(statement)
    ]

  async def relation_distances(
    self,
    profile: EmbeddingProfileModel,
    query_vector: QueryEmbedding,
    ids: tuple[int, ...],
  ) -> dict[int, float]:
    if profile.segmented:
      hits = self._passage_candidates(
        profile,
        (query_vector.first, *query_vector.rest),
        VectorRetrievalOptions(entity_types=frozenset({"relation"})),
        {},
        ids,
      )
      assert hits is not None
      rows = await self._session.execute(
        sqlalchemy.select(hits.c.relation_id, hits.c.distance)
      )
      return {identity: distance for identity, distance in rows}
    statement, _ = self._fresh_relation_distances(profile, query_vector.first)
    result = await self._session.execute(statement.where(col(RelationModel.id).in_(ids)))
    return {cast(int, relation.id): distance for relation, distance in result}

  async def upsert(self, blocks: list[dict], relations: list[dict]) -> None:
    for model, key, rows in (
      (BlockEmbeddingModel, "block", blocks),
      (RelationEmbeddingModel, "relation", relations),
    ):
      if not rows:
        continue
      statement = insert(model).values(rows)
      await self._session.execute(
        statement.on_conflict_do_update(
          index_elements=["profile", key],
          set_={
            "embedding": statement.excluded.embedding,
            "updated_at": sqlalchemy.func.current_timestamp(),
          },
        )
      )
