from extensions.twitter.resolver import TweetResolver
from inkcre_core.schemas.info_base.block import BlockModel


async def test_legacy_references_do_not_open_media_or_replace_full_content(monkeypatch):
  from inkcre_core.business.info_base.resolver import ResolverManager, TextResolver
  from inkcre_core.business.info_base.services import BlockService
  from inkcre_core.schemas.info_base.relation import RelationModel

  monkeypatch.setitem(ResolverManager.RESOLVER_CLS, "core.text.v1", TextResolver)
  post = BlockModel(
    id=1, resolver=TweetResolver.__rsotype__, content='{"id":1,"text":"Link"}'
  )
  link = BlockModel(id=2, resolver="core.text.v1", content="https://example.org/item")
  edges = (
    RelationModel(from_block_id=1, to_block_id=2, content="entities:url"),
    RelationModel(from_block_id=1, to_block_id=3, content="attachment:photo"),
  )
  media = BlockModel(id=3, resolver="unloaded", content="photo")

  async def fetch(ids):
    return tuple(block for block in (link, media) if block.id in ids)

  reader = TweetResolver(post, edges)
  assert await reader.get_text() == "Link"
  post.content = '{"id":1,"text":"Edited [link]"}'
  assert await reader.get_text(refresh=True) == "Edited [link]"
  monkeypatch.setattr(BlockService, "get_many", fetch)
  assert [item.url for item in await reader.read_references()] == [link.content]
  media.resolver = TextResolver.__rsotype__
  full = await reader.get_solved_content()
  assert full.links == [link.content] and full.attachments == ["photo"]
