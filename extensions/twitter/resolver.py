import json

from app.business.info_base.resolver import (
  DocumentResolver,
  Resolver,
  ResolverManager,
  TextProjectionContext,
)
from app.business.info_base.resolver.label import format_label
from app.business.info_base.services import BlockService
from app.schemas.info_base.block import BlockForm
from app.schemas.info_base.main import StarsGraphForm
from inkcre_core.business.info_base.resolver.references import MaterialReference

from .model import TwitterIdentity, TwitterMedia, TwitterPost, TwitterUser, UrlEntity
from .reconcile import (
  MEDIA,
  MEDIA_RESOLVER,
  POST,
  POST_RESOLVER,
  USER,
  USER_RESOLVER,
  is_archive_reference,
)
from .schema import Tweet


class TweetResolver(Resolver[Tweet, str], rso_type="extensions.twitter.tweet.v1"):
  async def _tweet(self, refresh: bool) -> Tweet:
    return Tweet.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
    include_media: bool = True,
  ) -> Tweet:
    tweet = await self._tweet(refresh)

    links = [
      edge
      for edge in await self.get_relations(include_in=False, refresh=refresh)
      if edge.content == "entities:url"
      or (include_media and edge.content.startswith("attachment:"))
    ]
    blocks = {
      block.id: block
      for block in await BlockService.get_many({edge.to_block_id for edge in links})
    }
    tweet.attachments = []
    tweet.links = []
    for edge in links:
      block = blocks.get(edge.to_block_id)
      if block is None:
        continue
      solved = await ResolverManager.get(block).get_solved_content(
        refresh=refresh, materialize_missing=materialize_missing
      )
      if edge.content == "entities:url":
        if isinstance(solved, str):
          tweet.links.append(solved)
      else:
        tweet.attachments.append(solved)
    return tweet

  async def read_references(self) -> list[MaterialReference]:
    """Read persisted URL entities on earlier archived tweets."""
    tweet = await self._get_solved_content(include_media=False, materialize_missing=False)
    return [MaterialReference(url=url) for url in tweet.links or () if url]

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    """Return the text of the tweet."""
    return (await self._tweet(refresh)).text

  async def get_label(self, *, refresh: bool = False) -> str:
    root = await self._tweet(refresh)
    return format_label(
      "tweet",
      root.text or str(root.id),
      first_line=True,
    )

  @classmethod
  def create_block(cls, content: Tweet, storage: int | None = None) -> BlockForm:
    """Create a BlockForm from Tweet."""
    tweet_dict = content.model_dump(exclude={"attachments", "links"})
    return BlockForm(
      resolver=cls.__rsotype__,
      content=json.dumps(tweet_dict),
      storage=storage,
    )

  @classmethod
  def create_graph(cls, content: Tweet) -> StarsGraphForm:
    """Create a StarsGraphForm from Tweet."""
    return StarsGraphForm(block=cls.create_block(content), out_arcs=())


class ArchivePostResolver(
  Resolver[TwitterPost | TwitterIdentity, str], rso_type=POST_RESOLVER
):
  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> TwitterPost | TwitterIdentity:
    raw = await self.get_raw_content(refresh=refresh)
    return POST.decode(raw)

  async def read_references(self) -> list[MaterialReference]:
    """Read the expanded destinations in the saved post, without querying X."""
    post = await self.get_solved_content(materialize_missing=False)
    if not isinstance(post, TwitterPost) or not post.text:
      return []
    return [
      MaterialReference(url=entity.expanded)
      for entity in post.text.entities or ()
      if isinstance(entity, UrlEntity) and entity.expanded
    ]

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del materialize_missing
    post = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    parts = [f"https://x.com/i/status/{post.id}", post.id]
    if isinstance(post, TwitterIdentity):
      return "\n".join(parts)
    parts.append(f"author: {post.authorId}")
    if context != "lexical":
      for relation in await self.get_relations(include_in=False, refresh=refresh):
        if not is_archive_reference(relation.content, author_only=True):
          continue
        author = await BlockService.get(relation.to_block_id)
        if author is not None and author.resolver == USER_RESOLVER:
          user = USER.decode(author.content)
          if isinstance(user, TwitterUser) and user.id == post.authorId:
            parts.append(f"{user.name} @{user.handle}")
        break
    if post.text is not None:
      parts.append(post.text.text)
    if post.article is not None:
      parts.append(post.article.title)
      if post.article.blocks is not None:
        parts.extend(block.text for block in post.article.blocks)
      elif post.article.preview is not None:
        parts.append(post.article.preview)
    return "\n".join(parts)

  async def get_label(self, *, refresh: bool = False) -> str:
    post = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    text = (
      post.text.text if isinstance(post, TwitterPost) and post.text is not None else post.id
    )
    return format_label("tweet", text or post.id, first_line=True)


class ArchiveUserResolver(
  DocumentResolver[TwitterUser | TwitterIdentity, str], rso_type=USER_RESOLVER
):
  content_model = USER.model
  decode_inline = False

  @classmethod
  def decode_json(cls, raw: str | bytes) -> TwitterUser | TwitterIdentity:
    return USER.decode(raw)

  def text_from(self, user: TwitterUser | TwitterIdentity) -> str:
    if isinstance(user, TwitterIdentity):
      return user.id
    return "\n".join(
      value
      for value in (
        user.id,
        f"{user.name} @{user.handle}",
        f"https://x.com/{user.handle}",
        user.bio.text if user.bio is not None else None,
        user.location,
        user.website,
      )
      if value is not None
    )

  def label_from(self, user: TwitterUser | TwitterIdentity) -> str:
    return format_label(
      "twitter user", f"@{user.handle}" if isinstance(user, TwitterUser) else user.id
    )


class ArchiveMediaResolver(
  DocumentResolver[TwitterMedia | TwitterIdentity, str], rso_type=MEDIA_RESOLVER
):
  content_model = MEDIA.model
  decode_inline = False
  media_kind = "remote"

  async def read_media(self) -> tuple[str, bytes] | None:
    from .media_storage import (
      _download_urls,
      _fetch_media,
      _IMAGE_RESOLVER,
      _VIDEO_RESOLVER,
    )

    media = await self.get_solved_content(materialize_missing=False)
    if not isinstance(media, TwitterMedia) or not (urls := _download_urls(media)):
      return None
    if media.type == "photo":
      return "image", await _fetch_media(urls, _IMAGE_RESOLVER)
    return "video", await _fetch_media(urls, _VIDEO_RESOLVER)

  @classmethod
  def decode_json(cls, raw: str | bytes) -> TwitterMedia | TwitterIdentity:
    return MEDIA.decode(raw)

  def text_from(self, media: TwitterMedia | TwitterIdentity) -> str:
    if isinstance(media, TwitterIdentity):
      return media.id
    return "\n".join(
      value
      for value in (media.id, media.alt, media.title, media.description)
      if value is not None
    )

  def label_from(self, media: TwitterMedia | TwitterIdentity) -> str:
    label = (
      media.title or media.alt or media.id if isinstance(media, TwitterMedia) else media.id
    )
    return format_label("twitter media", label, first_line=True)
