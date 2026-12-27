"""Isolated PostgreSQL data for media workflows."""

import pytest

from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.resolver.audio import AUDIO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.image import IMAGE_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.video import VIDEO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.business.organization import (
  MEDIA_INTERPRETATION_CONFIG_KEY,
  register_core_organization_behaviors,
)
from tests.database import isolated_config

CONFIG_KEYS = (
  IMAGE_RESOLVER_CONFIG_KEY,
  AUDIO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_KEY,
)


@pytest.fixture
async def media_graph(empty_graph):
  register_core_resolvers()
  register_core_organization_behaviors()
  await StorageManager.setup_builtin_storages_async()
  with isolated_config(*CONFIG_KEYS):
    yield


async def add_media(
  uow: GraphUnitOfWork, resolver: str, data: bytes, *, filename: str | None = None
) -> BlockModel:
  storage = StorageManager.from_record(await uow.storage.get(-4))
  assert isinstance(storage, WritableStorage)
  pointer = await storage.create_content(data, uow.storage)
  content = FileMetadata(filename=filename).wrap(pointer) if filename else pointer
  block = await uow.blocks.create(BlockForm(resolver=resolver, storage=-4, content=content))
  assert block.id is not None
  return block


async def store_media(
  resolver: str, data: bytes, *, filename: str | None = None
) -> BlockModel:
  async with graph_uow() as uow:
    return await add_media(uow, resolver, data, filename=filename)
