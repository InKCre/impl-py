import pytest

from inkcre_core.business.info_base.resolver import (
  FileResolver,
  ResolverManager,
  TextResolver,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.schemas.info_base.block import BlockModel


async def test_empty_text_is_distinct_from_missing_resolver_and_unsupported_text():
  empty = TextResolver(BlockModel(id=1, resolver="core.text.v1", content=""))
  assert await empty.get_text() == ""

  file = FileResolver(BlockModel(id=2, resolver="core.file.v1", content="ref"))
  with pytest.raises(UnsupportedResolverCapability):
    await file.get_text()

  with pytest.raises(UnknownResolverError):
    ResolverManager.get(BlockModel(id=3, resolver="unknown.v1", content=""))


@pytest.mark.database
async def test_directional_reads_follow_the_latest_complete_snapshot(empty_graph):
  from inkcre_core.schemas.info_base.block import BlockForm
  from tests.database import seed_block, seed_relation

  source, target = (
    seed_block(BlockForm(resolver="core.text.v1", content=text)) for text in ("a", "b")
  )
  assert source.id and target.id
  outgoing = seed_relation(source.id, target.id, "body")
  reader = TextResolver(source, (outgoing,))
  assert await reader.get_relations(include_in=False) == (outgoing,)

  incoming = seed_relation(target.id, source.id, "reply")
  assert await reader.get_relations(include_out=False, refresh=True) == (incoming,)
  assert {e.id for e in await reader.get_relations()} == {incoming.id, outgoing.id}
  assert await reader.get_relations(include_in=False, include_out=False) == ()
