from extensions.twitter.resolver import TweetResolver
from inkcre_core.schemas.info_base.block import BlockModel


def test_legacy_tweet_text_needs_no_media_or_link_graph(async_runner):
  block = BlockModel(
    id=1, resolver=TweetResolver.__rsotype__, content='{"id":1,"text":"First [photo]"}'
  )
  reader = TweetResolver(block)
  assert async_runner.run(reader.get_text()) == "First [photo]"
  block.content = '{"id":1,"text":"Edited [link]"}'
  assert async_runner.run(reader.get_text(refresh=True)) == "Edited [link]"
