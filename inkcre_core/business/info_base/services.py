from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
import typing

from inkcre_core.schemas.info_base.block import (
  BlockModel,
  BlockID,
  BlockMetadata,
  ResolverType,
)
from inkcre_core.schemas.info_base.relation import (
  RelationModel,
  RelationID,
  RelationMetadata,
)
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.persistence.info_base.repository import BlockRepository, RelationRepository
from inkcre_core.persistence.info_base.uow import (
  GraphUnitOfWork,
  entity_read_uow,
  graph_read_uow,
  graph_uow,
)


def _graph_method[R, T, **P](
  method: Callable[typing.Concatenate[R, P], Awaitable[T]],
  repository: Callable[[GraphUnitOfWork], R],
) -> Callable[typing.Concatenate[type[object], P], Coroutine[object, object, T]]:
  """Expose a single repository operation in its own graph transaction."""

  @wraps(method)
  async def invoke(_cls: type[object], /, *args: P.args, **kwargs: P.kwargs) -> T:
    async with graph_uow() as uow:
      return await method(repository(uow), *args, **kwargs)

  return invoke


def _blocks(uow: GraphUnitOfWork) -> BlockRepository:
  return uow.blocks


def _relations(uow: GraphUnitOfWork) -> RelationRepository:
  return uow.relations


class BlockService:
  metadata = classmethod(_graph_method(BlockRepository.metadata, _blocks))
  get_random_many = classmethod(_graph_method(BlockRepository.get_random_many, _blocks))
  get_random = classmethod(_graph_method(BlockRepository.get_random, _blocks))
  edit_block = classmethod(_graph_method(BlockRepository.edit_block, _blocks))
  delete = classmethod(_graph_method(BlockRepository.delete, _blocks))
  get_recent = classmethod(_graph_method(BlockRepository.get_recent, _blocks))
  create = classmethod(_graph_method(BlockRepository.create, _blocks))

  @staticmethod
  async def query_blocks(
    filters: BlockQueryFilters,
    *,
    limit: int,
    after: int | None = None,
  ) -> list[dict]:
    """Read bounded exact-AND references, independent of retrieval records."""
    if not filters.has_conditions:
      raise ValueError("At least one Block filter is required")
    if not 1 <= limit <= 100:
      raise ValueError("Block query limit must be between 1 and 100")
    async with graph_uow() as uow:
      return await uow.blocks.query_blocks(filters, limit=limit, after=after)

  @staticmethod
  async def get_many(block_ids: typing.Collection[BlockID]) -> tuple[BlockModel, ...]:
    async with graph_uow() as uow:
      return await uow.blocks.get_many(block_ids)

  @staticmethod
  async def get_many_indexed(
    block_ids: typing.Collection[BlockID],
  ) -> dict[int, BlockModel]:
    async with graph_read_uow() as uow:
      return await uow.blocks.get_many_indexed(block_ids)

  @staticmethod
  async def get(block_id: BlockID) -> typing.Optional[BlockModel]:
    async with graph_uow() as uow:
      return await uow.blocks.get(block_id)


class RelationService:
  get_many = classmethod(_graph_method(RelationRepository.get_many, _relations))
  aggregate = classmethod(_graph_method(RelationRepository.aggregate, _relations))
  get_by_id = classmethod(_graph_method(RelationRepository.get_by_id, _relations))
  missing_targets = classmethod(
    _graph_method(RelationRepository.missing_targets, _relations)
  )
  get_endpoint_page = classmethod(
    _graph_method(RelationRepository.get_endpoint_page, _relations)
  )
  get = classmethod(_graph_method(RelationRepository.get, _relations))
  update = classmethod(_graph_method(RelationRepository.update, _relations))
  delete = classmethod(_graph_method(RelationRepository.delete, _relations))
  create = classmethod(_graph_method(RelationRepository.create, _relations))

  @staticmethod
  async def get_text(
    relation: RelationModel,
    *,
    refresh: bool = False,
    excluded_resolvers: tuple[ResolverType, ...] = (),
  ) -> str | None:
    """Project one directed dynamic property through Block-local endpoint labels."""
    if not relation.content.strip():
      return None
    async with graph_uow() as uow:
      endpoints = await uow.blocks.get_many_indexed(
        (relation.from_block_id, relation.to_block_id)
      )
    from_block = endpoints.get(relation.from_block_id)
    to_block = endpoints.get(relation.to_block_id)
    if from_block is None or to_block is None:
      return None

    if from_block.resolver in excluded_resolvers or to_block.resolver in excluded_resolvers:
      return None

    from inkcre_core.business.info_base.resolver import ResolverManager

    subject = await ResolverManager.get(from_block).get_label(refresh=refresh)
    value = await ResolverManager.get(to_block).get_label(refresh=refresh)
    if not subject.strip() or not value.strip():
      return None
    return f"subject:\n{subject}\nproperty:\n{relation.content}\nvalue:\n{value}"


async def get_entity_records(
  block_ids: typing.Collection[BlockID], relation_ids: typing.Collection[RelationID]
) -> tuple[dict[BlockID, BlockModel], dict[RelationID, RelationModel]]:
  """Read both entity kinds before any content hydration."""
  async with entity_read_uow(block_ids, relation_ids) as uow:
    return (
      await uow.blocks.get_many_indexed(block_ids),
      await uow.relations.get_many_indexed(relation_ids),
    )


async def get_entity_metadata(
  block_ids: typing.Collection[BlockID], relation_ids: typing.Collection[RelationID]
) -> tuple[dict[BlockID, BlockMetadata], dict[RelationID, RelationMetadata]]:
  async with entity_read_uow(block_ids, relation_ids) as uow:
    return await uow.blocks.metadata(block_ids), await uow.relations.metadata(relation_ids)
