from __future__ import annotations

import asyncio
import datetime
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
import html
import re
import time
import typing
from authlib.integrations.httpx_client import AsyncOAuth2Client, OAuthError  # pyrefly: ignore[untyped-import]
import httpx
import pydantic
from .model import TwitterBatch, TwitterID
from . import Extension
from .setup_flow import TOKEN_URL, TwitterExtensionState, TwitterSetupConflict


class TwitterAPIResult(pydantic.BaseModel):
  next_page: str | None = None
  batch: TwitterBatch
  primary_post_ids: tuple[TwitterID, ...]
  bookmark_user_id: TwitterID


def _instant(value: str | datetime.datetime) -> str:
  if isinstance(value, str):
    try:
      value = datetime.datetime.fromisoformat(value)
    except ValueError:
      value = parsedate_to_datetime(value)
  if value.tzinfo is None:
    raise ValueError("Twitter provider returned a timestamp without a timezone")
  return (
    value.astimezone(datetime.timezone.utc)
    .isoformat(timespec="seconds")
    .replace("+00:00", "Z")
  )


def _observed_at() -> str:
  return (
    datetime.datetime.now(datetime.timezone.utc)
    .isoformat(timespec="milliseconds")
    .replace("+00:00", "Z")
  )


def _media_id(media: dict) -> str | None:
  if media.get("id"):
    return str(media["id"])
  match = re.fullmatch(r"(?:3|7|13)_([1-9][0-9]*)", media.get("media_key", ""))
  return match[1] if match else None


_MEDIA_KINDS = {"photo": "photo", "video": "video", "animated_gif": "gif"}


def _known(**fields: object) -> dict[str, object]:
  """A missing provider fact must not clear the previously archived value."""
  return {key: value for key, value in fields.items() if value is not None}


def _official_archive(
  raw_tweets: list[dict], includes: dict, observed_at: str
) -> TwitterBatch:
  media = []
  media_ids = {}
  for raw in includes.get("media", ()):
    media_id = _media_id(raw)
    if media_id is None:
      continue
    media_ids[raw["media_key"]] = media_id
    kind = _MEDIA_KINDS.get(raw["type"])
    url = raw.get("url") if kind == "photo" else raw.get("preview_image_url")
    if kind is None or not url:
      continue
    details = _known(
      width=raw.get("width"), height=raw.get("height"), alt=raw.get("alt_text")
    )
    if variants := raw.get("variants"):
      details["video"] = {
        **_known(durationMs=raw.get("duration_ms")),
        "variants": [
          _known(url=v["url"], type=v["content_type"], bitrate=v.get("bit_rate"))
          for v in variants
        ],
      }
    media.append({"id": media_id, "type": kind, "url": url, **details})
  posts = []
  for raw in [*raw_tweets, *includes.get("tweets", ())]:
    post: dict[str, object] = {
      "id": raw["id"],
      "authorId": raw["author_id"],
      "createdAt": _instant(raw["created_at"]),
    }
    references = {
      reference["type"]: reference["id"] for reference in raw.get("referenced_tweets", ())
    }
    if "retweeted" in references:
      post["repostOf"] = references["retweeted"]
    else:
      post["text"] = {
        "text": html.unescape(raw.get("note_tweet", {}).get("text", raw["text"]))
      }
      if "replied_to" in references:
        post["replyTo"] = {"postId": references["replied_to"]}
      if "quoted" in references:
        post["quote"] = {"postId": references["quoted"]}
      if raw.get("conversation_id") and raw["conversation_id"] != raw["id"]:
        post["conversationId"] = raw["conversation_id"]
      post.update(_known(lang=raw.get("lang"), sensitive=raw.get("possibly_sensitive")))
      attached = [
        media_ids[key]
        for key in raw.get("attachments", {}).get("media_keys", ())
        if key in media_ids
      ]
      if attached:
        post["mediaIds"] = attached
      metrics = raw.get("public_metrics", {})
      counts = _known(
        replies=metrics.get("reply_count"),
        reposts=metrics.get("retweet_count"),
        quotes=metrics.get("quote_count"),
        likes=metrics.get("like_count"),
        bookmarks=metrics.get("bookmark_count"),
        views=metrics.get("impression_count"),
      )
      if counts:
        post.update(counts=counts, countsObservedAt=dict.fromkeys(counts, observed_at))
    posts.append(post)
  return TwitterBatch.model_validate({"posts": posts, "media": media})


class TwitterAPI(pydantic.BaseModel, frozen=True):
  """Pin the authorized reader for this traversal. Refresh credentials per request."""

  user_id: TwitterID
  authorization_id: str
  _retry_at: typing.ClassVar[int] = 0

  @classmethod
  async def from_extension(cls) -> TwitterAPI:
    state = await Extension.get_state_async()
    config = Extension.get_config()
    if config.backend == "twikit":
      raise TwitterSetupConflict(
        "Twikit collection has ended. Save an OAuth application and authorize "
        "the bookmark account in X setup."
      )
    account = state.connected_account(config)
    if account is None:
      raise TwitterSetupConflict("Twitter account is not connected")
    return cls(user_id=account.user_id, authorization_id=account.authorization_id)

  async def _client(self) -> httpx.AsyncClient:
    latest = await Extension.get_state_async()
    config = Extension.get_config()
    account = latest.connected_account(config)
    if account is None or account.authorization_id != self.authorization_id:
      raise TwitterSetupConflict("Twitter authorization changed before provider access")
    request_token = dict(account.token)

    async def update_token(token: Mapping[str, object], **_: object) -> None:
      def update(state: TwitterExtensionState) -> TwitterExtensionState:
        if state.account is None or state.account.authorization_id != self.authorization_id:
          raise TwitterSetupConflict("Twitter authorization changed during refresh")
        if state.account.token != request_token:
          raise TwitterSetupConflict("Twitter token changed during refresh")
        state.account.token = dict(token)
        return state

      await Extension.mutate_state_async(update)

    client = AsyncOAuth2Client(
      client_id=config.client_id,
      client_secret=config.client_secret,
      token=dict(request_token),
      token_endpoint=TOKEN_URL,
      token_endpoint_auth_method="client_secret_basic",
      update_token=update_token,
      timeout=10,
    )
    return typing.cast(httpx.AsyncClient, client)

  async def _bookmarks(self, query: Mapping[str, str | int]) -> dict:
    def require_reconnect(state: TwitterExtensionState) -> TwitterExtensionState:
      if state.account and state.account.authorization_id == self.authorization_id:
        state.account.reconnect_required = True
      return state

    url = f"https://api.x.com/2/users/{self.user_id}/bookmarks"
    for _ in range(4):
      if (delay := TwitterAPI._retry_at - time.time()) > 0:
        await asyncio.sleep(delay)
      async with await self._client() as client:
        try:
          response = await client.get(url, params=query)
          if response.status_code == 429:
            if value := response.headers.get("x-rate-limit-reset"):
              TwitterAPI._retry_at = int(value) + 5
            continue
          response.raise_for_status()
        except (OAuthError, httpx.HTTPError) as error:
          if isinstance(error, OAuthError) or (
            isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 401
          ):
            await Extension.mutate_state_async(require_reconnect)
            raise RuntimeError("Twitter authorization requires reconnection") from None
          raise RuntimeError("Twitter API request failed") from error
        payload = response.json()
        if not isinstance(payload, dict):
          raise RuntimeError("Twitter API returned an invalid response")
        return payload
    raise RuntimeError("Twitter API rate limit exceeded after retries")

  async def get_bookmarks(
    self, max_results: int = 20, page: str | None = None
  ) -> TwitterAPIResult:
    bookmarks_query: dict[str, str | int] = {
      "max_results": max_results,
      "tweet.fields": (
        "author_id,created_at,attachments,entities,lang,conversation_id,"
        "referenced_tweets,public_metrics,possibly_sensitive,note_tweet"
      ),
      "media.fields": (
        "alt_text,media_key,url,type,preview_image_url,width,height,duration_ms,variants"
      ),
      "expansions": "attachments.media_keys,referenced_tweets.id",
    }
    if page:
      bookmarks_query["pagination_token"] = page
    res = await self._bookmarks(bookmarks_query)
    batch = _official_archive(res.get("data", []), res.get("includes", {}), _observed_at())
    return TwitterAPIResult(
      next_page=res.get("meta", {}).get("next_token"),
      batch=batch,
      primary_post_ids=tuple(post["id"] for post in res.get("data", ())),
      bookmark_user_id=self.user_id,
    )
