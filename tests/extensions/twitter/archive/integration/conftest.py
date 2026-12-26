from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from extensions.twitter import Extension
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.source import SourceManager
from tests.extensions.runtime_support import publish_extension


@pytest.fixture
def peer(monkeypatch, empty_graph):
  config = SimpleNamespace(http_public_base_url="https://core.example")
  monkeypatch.setattr(
    SourceManager, "sync_source_types_async", AsyncMock(return_value=None)
  )
  monkeypatch.setattr(
    PeerManager, "get_current_config_async", AsyncMock(return_value=config)
  )
  published = publish_extension(Extension)
  try:
    yield published.app
  finally:
    published.unpublish()


@pytest.fixture
async def client(peer):
  async with httpx.AsyncClient(
    base_url="https://core.example", transport=httpx.ASGITransport(app=peer)
  ) as client:
    yield client
