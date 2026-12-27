import datetime
from dataclasses import dataclass
from typing import Protocol, cast

import sqlalchemy
from pgvector.sqlalchemy import VECTOR
import sqlalchemy.orm
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
import sqlmodel
from sqlmodel import col

from inkcre_core.persistence.repository import Repository, in_ids
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockModel, ResolverType
from inkcre_core.schemas.info_base.main import Vector
from inkcre_core.persistence.info_base.filters import block_predicates
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.pagination import RankWindow
from inkcre_core.schemas.semantic_retrieval import (
  SemanticEntityType,
  VectorRetrievalOptions,
)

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


@dataclass(frozen=True)
class _Index[Row: tuple[object, ...]]:
  """One eligible entity with its optional embedding and update dependencies."""

  entity: type[BlockModel] | type[RelationModel]
  record: type[BlockEmbeddingModel] | type[RelationEmbeddingModel]
  statement: sqlalchemy.Select[Row]
  endpoints: tuple[type[BlockModel], ...] = ()

  def page(self, cursor: int, size: int):
    key = col(self.entity.id)
    return self.statement.where(key > cursor).order_by(key).limit(size)

  def current(self, profile: EmbeddingProfileModel) -> sqlalchemy.ColumnElement[bool]:
    updated = col(self.record.updated_at)
    return sqlalchemy.and_(
      sqlalchemy.func.vector_dims(col(self.record.embedding)) == profile.dimensions,
      updated >= profile.updated_at,
      updated >= col(self.entity.updated_at),
      *(updated >= col(block.updated_at) for block in self.endpoints),
    )

  def distances(
    self,
    profile: EmbeddingProfileModel,
    query_vector: Vector | sqlalchemy.BindParameter,
    options: VectorRetrievalOptions | None = None,
  ):
    vector = col(self.record.embedding)
    distance = cast(_VectorColumn, vector).cosine_distance(query_vector).label("distance")
    eligible = self.current(profile)
    statement = self.statement.with_only_columns(self.entity, distance).where(
      sqlalchemy.func.vector_norm(vector) > 0
    )
    if options is not None:
      if self.entity is BlockModel:
        statement = statement.where(*block_predicates(options.filters))
      if options.min_score is not None:
        # PostgreSQL may evaluate a WHERE distance before the dimension predicate.
        eligible = sqlalchemy.case((eligible, distance <= 1 - options.min_score))
    return statement.where(eligible), distance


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

  def _blocks(
    self, profile_id: int | None
  ) -> _Index[tuple[BlockModel, BlockEmbeddingModel | None]]:
    statement = (
      sqlalchemy.select(BlockModel, sqlalchemy.Nullable(BlockEmbeddingModel))
      .outerjoin(
        BlockEmbeddingModel,
        sqlalchemy.and_(
          col(BlockEmbeddingModel.profile) == profile_id,
          col(BlockEmbeddingModel.block) == col(BlockModel.id),
        ),
      )
      .where(*self._vector_eligible(BlockModel))
    )
    return _Index(BlockModel, BlockEmbeddingModel, statement)

  def _relations(
    self, profile_id: int | None
  ) -> _Index[
    tuple[
      RelationModel,
      RelationEmbeddingModel | None,
      datetime.datetime | None,
      datetime.datetime | None,
    ]
  ]:
    from_block = sqlalchemy.orm.aliased(BlockModel)
    to_block = sqlalchemy.orm.aliased(BlockModel)
    statement = (
      sqlalchemy.select(
        RelationModel,
        sqlalchemy.Nullable(RelationEmbeddingModel),
        sqlalchemy.Nullable(col(from_block.updated_at)),
        sqlalchemy.Nullable(col(to_block.updated_at)),
      )
      .outerjoin(
        RelationEmbeddingModel,
        sqlalchemy.and_(
          col(RelationEmbeddingModel.profile) == profile_id,
          col(RelationEmbeddingModel.relation) == col(RelationModel.id),
        ),
      )
      .join(from_block, col(from_block.id) == col(RelationModel.from_block_id))
      .join(to_block, col(to_block.id) == col(RelationModel.to_block_id))
      .where(*self._vector_eligible(from_block, to_block))
    )
    return _Index(RelationModel, RelationEmbeddingModel, statement, (from_block, to_block))

  async def candidate_blocks(
    self,
    profile_id: int,
    cursor: int,
    page_size: int,
    *,
    selected: tuple[int, ...] | None = None,
  ):
    statement = self._blocks(profile_id).page(cursor, page_size)
    if selected is not None:
      statement = statement.where(in_ids(col(BlockModel.id), selected))
    return (await self._session.execute(statement)).all()

  async def selected_blocks(
    self, profile: EmbeddingProfileModel, selected: tuple[int, ...]
  ):
    index = self._blocks(profile.id)
    statement = (
      index.page(0, len(selected))
      .where(in_ids(col(BlockModel.id), selected))
      .with_only_columns(BlockModel, index.current(profile))
    )
    return (await self._session.execute(statement)).all()

  async def lock_selected(
    self, profile: EmbeddingProfileModel, expected: dict[int, datetime.datetime]
  ) -> bool:
    # A late provider response must not make an older projection look current.
    version = await self._session.scalar(
      sqlalchemy.select(col(EmbeddingProfileModel.updated_at))
      .where(col(EmbeddingProfileModel.id) == profile.id)
      .with_for_update(read=True)
    )
    statement = (
      sqlalchemy.select(col(BlockModel.id), col(BlockModel.updated_at))
      .where(in_ids(col(BlockModel.id), expected.keys()))
      .order_by(col(BlockModel.id))
      .with_for_update(read=True)
    )
    actual = {key: value for key, value in await self._session.execute(statement)}
    return version == profile.updated_at and actual == expected

  async def candidate_relations(self, profile_id: int, cursor: int, page_size: int):
    return (
      await self._session.execute(self._relations(profile_id).page(cursor, page_size))
    ).all()

  async def pending(
    self,
    profile: EmbeddingProfileModel,
    kind: SemanticEntityType,
    cursor: int,
    size: int,
    cutoff: datetime.datetime | None,
  ) -> tuple[BlockModel | RelationModel, ...]:
    index = self._blocks(profile.id) if kind == "block" else self._relations(profile.id)
    updated = col(index.record.updated_at)
    # Rebuild freezes its own cutoff; incremental maintenance follows live inputs.
    stale = updated < cutoff if cutoff is not None else ~index.current(profile)
    statement = (
      index.page(cursor, size)
      .with_only_columns(index.entity)
      .where(sqlalchemy.or_(updated.is_(None), stale))
    )
    return tuple(await self._session.scalars(statement))

  def candidates(
    self,
    profile: EmbeddingProfileModel,
    query_vector: Vector,
    options: VectorRetrievalOptions,
    *,
    per_type_limit: int | None = None,
  ):
    """Keep ids and distances until after the global Block/Relation page is selected."""
    vector = sqlalchemy.bindparam("query_vector", query_vector, type_=VECTOR())
    branches = []
    for kind in ("block", "relation"):
      if kind not in options.entity_types:
        continue
      if kind == "relation" and options.filters and options.filters.has_conditions:
        continue
      index = self._blocks(profile.id) if kind == "block" else self._relations(profile.id)
      matches, distance = index.distances(profile, vector, options)
      key = col(index.entity.id)
      empty = sqlalchemy.cast(sqlalchemy.null(), sqlalchemy.Integer)
      hits = matches.with_only_columns(
        (key if kind == "block" else empty).label("block_id"),
        (key if kind == "relation" else empty).label("relation_id"),
        distance,
      )
      if per_type_limit is not None:
        hits = hits.order_by(distance, key).limit(per_type_limit)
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
    query_vector: Vector,
    options: VectorRetrievalOptions,
    *,
    window: RankWindow,
  ) -> list[tuple[BlockModel | RelationModel, float]]:
    hits = self.candidates(
      profile, query_vector, options, per_type_limit=window.offset + window.fetch_size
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
    return [
      (block if block is not None else relation, distance)
      for block, relation, distance in await self._session.execute(statement)
    ]

  async def relation_distances(
    self, profile: EmbeddingProfileModel, query_vector: Vector, ids: tuple[int, ...]
  ) -> dict[int, float]:
    statement, distance = self._relations(profile.id).distances(profile, query_vector)
    key = col(RelationModel.id)
    result = await self._session.execute(
      statement.with_only_columns(key, distance).where(key.in_(ids))
    )
    return {cast(int, identity): value for identity, value in result}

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
