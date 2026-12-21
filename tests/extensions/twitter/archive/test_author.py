"""The captured author UID is enough for reading and indexing a post."""

import json
from unittest.mock import AsyncMock

import pytest

from extensions.twitter.reconcile import POST_RESOLVER, REFERENCE_SCHEMA, USER_RESOLVER
from extensions.twitter.resolver import ArchivePostResolver, BlockService
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel


@pytest.mark.anyio
async def test_author_renames_affect_reading_but_never_lexical_text(monkeypatch):
  post = BlockModel(
    id=1,
    resolver=POST_RESOLVER,
    content=json.dumps(
      {
        "id": "31",
        "authorId": "17",
        "createdAt": "2026-01-01T00:00:00Z",
        "text": {"text": "hello"},
      }
    ),
  )
  edge = RelationModel(
    from_block_id=1,
    to_block_id=2,
    content=json.dumps({"schema": REFERENCE_SCHEMA, "type": "author"}),
  )
  resolver = ArchivePostResolver(post)
  relations = AsyncMock(return_value=(edge,))
  monkeypatch.setattr(resolver, "get_relations", relations)
  lookup = AsyncMock()
  monkeypatch.setattr(BlockService, "get", lookup)
  expected = "https://x.com/i/status/31\n31\nauthor: 17\nhello"
  assert await resolver.get_text(context="lexical") == expected
  relations.assert_not_awaited()
  lookup.assert_not_awaited()
  for name in ("before", "after"):
    lookup.return_value = BlockModel(
      id=2,
      resolver=USER_RESOLVER,
      content=json.dumps({"id": "17", "name": name, "handle": name}),
    )
    assert f"{name} @{name}" in await resolver.get_text()
    assert await resolver.get_text(context="lexical") == expected
  assert relations.await_count == lookup.await_count == 2
  relations.return_value = ()
  assert await resolver.get_text() == expected
