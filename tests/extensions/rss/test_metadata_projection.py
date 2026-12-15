import json

import pytest

from extensions.rss.resolver import FeedItemResolver, EnclosureResolver
from inkcre_core.schemas.info_base.block import BlockModel


@pytest.mark.parametrize(
  ("reader", "content", "expected"),
  [
    (
      FeedItemResolver,
      {"title": "Entry", "summary": "<p>Summary</p>", "authored_content": "Excerpt"},
      "Entry\n\nSummary\n\nExcerpt",
    ),
    (
      EnclosureResolver,
      {"family": "rss", "url": "https://example.org/clip", "title": "Clip"},
      "Clip",
    ),
  ],
)
def test_lexical_projection_does_not_discover_or_fetch_content(
  reader, content, expected, async_runner, monkeypatch
):
  block = BlockModel(id=17, resolver=reader.__rsotype__, content=json.dumps(content))
  resolver = reader(block)

  async def unexpected(*args, **kwargs):
    pytest.fail("Metadata projection must not consult adjacent content")

  monkeypatch.setattr(reader, "get_relations", unexpected)
  assert (
    async_runner.run(resolver.get_text(context="lexical", materialize_missing=True))
    == expected
  )
