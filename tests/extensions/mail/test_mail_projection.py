"""Text projections read only the message fields they present."""

import pytest

from inkcre_core.business.info_base.services import BlockService
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from extensions.mail.reconcile import EMAIL_RESOLVER
from extensions.mail.resolver import EmailResolver


@pytest.mark.parametrize(
  ("content", "expected"),
  [
    ('{"subject":"Report","message_id":"id@example.org"}', "Report"),
    ('{"message_id":"id@example.org"}', "id@example.org"),
    ("{}", "email"),
  ],
)
def test_email_lexical_reads_only_its_own_content(
  async_runner, monkeypatch, content, expected
):
  def unexpected_read(*args, **kwargs):
    pytest.fail("Email lexical maintenance traversed a graph neighbor")

  monkeypatch.setattr(EmailResolver, "get_relations", unexpected_read)
  monkeypatch.setattr(BlockService, "get_many", unexpected_read)
  block = BlockModel(id=101, resolver=EMAIL_RESOLVER, content=content)
  projection = async_runner.run(
    LexicalRetrievalManager._project(block, materialize_missing=False)
  )
  assert projection.text == expected
  assert (
    async_runner.run(
      EmailResolver(block).get_text(
        context="lexical", refresh=True, materialize_missing=False
      )
    )
    == expected
  )


def test_email_text_reads_only_the_chosen_body(async_runner, monkeypatch):
  email = BlockModel(id=1, resolver=EMAIL_RESOLVER, content='{"subject":"Report"}')
  plain = BlockModel(id=2, resolver="core.text.v1", content="Fallback")
  html = BlockModel(id=3, resolver="core.html.v1", content="<p>Selected</p>")
  edges = (
    RelationModel(from_block_id=1, to_block_id=1, content="parent:0"),
    RelationModel(
      from_block_id=1, to_block_id=4, content='{"role":"attachment","part_id":"2"}'
    ),
    RelationModel(
      from_block_id=1,
      to_block_id=2,
      content='{"role":"body","part_id":"1.1","alternative_groups":["1"]}',
    ),
    RelationModel(
      from_block_id=1,
      to_block_id=3,
      content='{"role":"body","part_id":"1.2","alternative_groups":["1"]}',
    ),
  )
  reads = []
  hydrate = BlockModel.get_hydrated_content

  async def trace(block, *, refresh=False):
    reads.append(block.id)
    return await hydrate(block, refresh=refresh)

  async def bodies(ids):
    assert set(ids) == {2, 3}
    return html, plain

  monkeypatch.setattr(BlockModel, "get_hydrated_content", trace)
  monkeypatch.setattr(BlockService, "get_many", bodies)
  reader = EmailResolver(email, edges)
  assert async_runner.run(reader.get_text()).strip() == "Report\n\nSelected"
  assert reads == [1, 3]
