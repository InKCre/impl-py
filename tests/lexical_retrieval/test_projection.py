from unittest.mock import patch

import pytest

from extensions.mail.resolver import (
  EmailResolver,
  MailingListResolver,
  MailMimePartResolver,
)
from extensions.mail.schema import CanonicalEmail, CanonicalMailingList, CanonicalMimePart
from extensions.rss import resolver as rss
from extensions.rss.schema import CanonicalEnclosure, CanonicalFeedItem
from extensions.telegram.resolver import TelegramAttachmentResolver
from extensions.telegram.schema import TelegramAttachment
from extensions.twitter.resolver import TweetResolver
from extensions.twitter.schema import Tweet
from inkcre_core.business.info_base.resolver import ResolverManager, TextResolver
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.schemas.info_base.block import BlockModel, FileMetadata


@pytest.mark.parametrize(
  ("reader", "root"),
  [
    (EmailResolver, CanonicalEmail(subject="A  B")),
    (EmailResolver, CanonicalEmail()),
    (MailingListResolver, CanonicalMailingList(list_id="list", name="Updates")),
    (MailMimePartResolver, CanonicalMimePart(media_type="image/png", filename="a.png")),
    (rss.FeedItemResolver, CanonicalFeedItem(authored_content="<p>Only</p>")),
    (rss.EnclosureResolver, CanonicalEnclosure(family="rss", url="https://example.org/a")),
    (TweetResolver, Tweet(id=7, text="First\nSecond")),
    (TweetResolver, Tweet(id=8, text="")),
    (
      TelegramAttachmentResolver,
      TelegramAttachment(kind="audio", file_id="a", file_unique_id="b"),
    ),
  ],
)
def test_index_matches_independent_reads_with_one_decode(async_runner, reader, root):
  block = BlockModel(id=1, resolver=reader.__rsotype__, content=root.model_dump_json())
  text = async_runner.run(reader(block).get_text(context="lexical"))
  label = async_runner.run(reader(block).get_label())
  with patch.object(
    type(root), "model_validate_json", wraps=type(root).model_validate_json
  ) as decode:
    record = async_runner.run(LexicalRetrievalManager._project(block))
    decode.assert_called_once()
  assert (record.text, record.label) == (text or None, label)


def test_feed_label_uses_rendered_body_only_as_a_fallback(async_runner):
  block = BlockModel(
    id=1,
    resolver=rss.FeedItemResolver.__rsotype__,
    content='{"authored_content":"<p>Only</p>"}',
  )
  with patch.object(rss.lxml_html, "fromstring", wraps=rss.lxml_html.fromstring) as render:
    record = async_runner.run(LexicalRetrievalManager._project(block))
    assert (record.text, record.label) == ("Only", "feed item <Only>")
    render.assert_called_once()
    block.content = '{"title":"Next","authored_content":"<p>New content</p>"}'
    assert async_runner.run(rss.FeedItemResolver(block).get_label()) == "feed item <Next>"
    render.assert_called_once()


def test_original_reader_uses_filename_before_label(async_runner, monkeypatch):
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  class OriginalReader(TextResolver, rso_type="test.original.v1"):
    async def get_text(self, *, context="default", refresh=False, materialize_missing=True):
      assert context == "lexical" and not materialize_missing
      return "text"

    async def get_label(self, *, refresh=False):
      assert self._block.storage is None
      return "label"

  block = BlockModel(id=1, resolver=OriginalReader.__rsotype__, content="data")
  project = LexicalRetrievalManager._project
  assert async_runner.run(project(block, materialize_missing=False)).label == "label"
  block.storage = -4
  block.content = FileMetadata(filename=" file.txt ").wrap("pointer")
  assert async_runner.run(project(block, materialize_missing=False)).label == "file.txt"
