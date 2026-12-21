import pytest

from inkcre_core.business.info_base.resolver import (
  FileResolver,
  ResolverManager,
  TextResolver,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.schemas.info_base.block import BlockModel


def test_empty_text_is_distinct_from_missing_resolver_and_unsupported_text(async_runner):
  empty = TextResolver(BlockModel(id=1, resolver="core.text.v1", content=""))
  assert async_runner.run(empty.get_text()) == ""

  file = FileResolver(BlockModel(id=2, resolver="core.file.v1", content="ref"))
  with pytest.raises(UnsupportedResolverCapability):
    async_runner.run(file.get_text())

  with pytest.raises(UnknownResolverError):
    ResolverManager.get(BlockModel(id=3, resolver="unknown.v1", content=""))


def test_directional_reads_follow_the_latest_complete_snapshot(async_runner, monkeypatch):
  from inkcre_core.business.info_base.services import RelationService
  from inkcre_core.schemas.info_base.relation import RelationModel

  outgoing = RelationModel(id=1, from_block_id=7, to_block_id=9, content="body")
  incoming = RelationModel(id=2, from_block_id=2, to_block_id=7, content="reply")
  resolver = TextResolver(
    BlockModel(id=7, resolver="core.text.v1", content=""), (outgoing,)
  )
  reads = []

  async def read(*, block_id, include_in, include_out):
    reads.append((block_id, include_in, include_out))
    return (incoming,) if include_in else ()

  monkeypatch.setattr(RelationService, "get", read)

  async def scenario():
    assert await resolver.get_relations(include_in=False) == (outgoing,)
    assert await resolver.get_relations(refresh=True) == (incoming,)
    assert await resolver.get_relations(include_in=False) == ()
    assert await resolver.get_relations(include_out=False, refresh=True) == (incoming,)
    assert await resolver.get_relations() == (incoming,)
    assert await resolver.get_relations(include_in=False, include_out=False) == ()
    assert reads == [(7, True, True), (7, True, False), (7, True, True)]

  async_runner.run(scenario())
