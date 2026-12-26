"""Isolated PostgreSQL data for media workflows."""

import pytest

from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.resolver.audio import AUDIO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.image import IMAGE_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.video import VIDEO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.storage import StorageManager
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
