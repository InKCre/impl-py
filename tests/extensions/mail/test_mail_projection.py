"""Email lexical maintenance needs only the indexed Block, including on refresh."""

import pytest

from inkcre_core.business.info_base.services import BlockService
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.schemas.info_base.block import BlockModel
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
