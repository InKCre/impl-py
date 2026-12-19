from typing import Protocol, cast

import sqlalchemy
import sqlalchemy.orm
from sqlalchemy.dialects.postgresql import insert
import sqlmodel
from sqlmodel import col

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.main import Vector
from inkcre_core.persistence.info_base.filters import block_predicates
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.semantic_retrieval import VectorRetrievalOptions

from inkcre_core.schemas.ai import (
  EmbeddingProfileID,
  EmbeddingProfileModel,
  BlockEmbeddingModel,
  RelationEmbeddingModel,
)


class _VectorColumn(Protocol):
  """pgvector adds this comparator to mapped embedding columns."""

  def cosine_distance(self, vector: Vector) -> sqlalchemy.ColumnElement[float]: ...


class SemanticRetrievalRepository(Repository):
  async def get_profile(
    self, profile_id: EmbeddingProfileID
  ) -> EmbeddingProfileModel | None:
    return await self._session.get(EmbeddingProfileModel, profile_id)

  async def list_profiles(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[EmbeddingProfileModel], int | None]:
    return await self._page(EmbeddingProfileModel, lambda row: row.id, limit, cursor)

  async def candidate_blocks(self, profile_id: int, cursor: int, page_size: int):
    statement = (
      sqlmodel.select(BlockModel, BlockEmbeddingModel)
      .outerjoin(
        BlockEmbeddingModel,
        sqlalchemy.and_(
          col(BlockEmbeddingModel.profile) == profile_id,
          col(BlockEmbeddingModel.block) == col(BlockModel.id),
        ),
      )
      .where(col(BlockModel.id) > cursor)
      .order_by(col(BlockModel.id))
      .limit(page_size)
    )
    return (await self._session.execute(statement)).all()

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
      .where(col(RelationModel.id) > cursor)
      .order_by(col(RelationModel.id))
      .limit(page_size)
    )
    return (await self._session.execute(statement)).all()

  async def retrieve_blocks(
    self,
    profile: EmbeddingProfileModel,
    query_vector: Vector,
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
        col(BlockEmbeddingModel.profile) == profile.id,
        col(BlockEmbeddingModel.updated_at) >= profile.updated_at,
        col(BlockEmbeddingModel.updated_at) >= col(BlockModel.updated_at),
        sqlalchemy.func.vector_dims(embedding) == profile.dimensions,
        sqlalchemy.func.vector_norm(embedding) > 0,
      )
      .order_by(distance, col(BlockModel.id))
      .limit(options.limit)
    )
    if options.min_score is not None:
      statement = statement.where(distance <= 1 - options.min_score)
    return (await self._session.execute(statement)).all()

  @staticmethod
  def _fresh_relation_distances(profile: EmbeddingProfileModel, query_vector: Vector):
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

  async def retrieve_relations(
    self,
    profile: EmbeddingProfileModel,
    query_vector: Vector,
    options: VectorRetrievalOptions,
  ):
    statement, distance = self._fresh_relation_distances(profile, query_vector)
    statement = statement.order_by(distance, col(RelationModel.id)).limit(options.limit)
    if options.min_score is not None:
      statement = statement.where(distance <= 1 - options.min_score)
    return (await self._session.execute(statement)).all()

  async def relation_distances(
    self, profile: EmbeddingProfileModel, query_vector: Vector, ids: tuple[int, ...]
  ) -> dict[int, float]:
    statement, _ = self._fresh_relation_distances(profile, query_vector)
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
