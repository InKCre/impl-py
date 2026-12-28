from __future__ import annotations

import abc
import asyncio
import datetime
from collections.abc import Mapping, Sequence
from email.utils import parsedate_to_datetime
import html
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import typing
from authlib.integrations.httpx_client import AsyncOAuth2Client, OAuthError  # pyrefly: ignore[untyped-import]
import httpx
import pydantic
import sqlmodel
import twikit
import twikit.media
from utils.datetime_ import get_timestamp
from .model import TwitterBatch, TwitterID, TwitterIdentity
from . import Extension
from .setup_flow import TOKEN_URL, TwitterExtensionState, TwitterSetupConflict


class TwitterAPIResult(sqlmodel.SQLModel):
  next_page: str | None = None
  previous_page: str | None = None
  batch: TwitterBatch = pydantic.Field(default_factory=TwitterBatch)
  primary_post_ids: tuple[str, ...] = ()
  bookmark_user_id: TwitterID | None = None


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


def _provider_counts(
  raw: Mapping[str, object], observed_at: str, *, likes: object, views: object = None
) -> dict[str, object]:
  counts = _known(
    replies=raw.get("reply_count"),
    reposts=raw.get("retweet_count"),
    quotes=raw.get("quote_count"),
    likes=likes,
    bookmarks=raw.get("bookmark_count"),
    views=views,
  )
  if not counts:
    return {}
  return {"counts": counts, "countsObservedAt": dict.fromkeys(counts, observed_at)}


def _media_details(
  dimensions: Mapping[str, object],
  alt: object,
  variants: Sequence[Mapping[str, object]] | None,
  *,
  bitrate: typing.Literal["bit_rate", "bitrate"],
  duration: object,
) -> dict[str, object]:
  details = _known(width=dimensions.get("width"), height=dimensions.get("height"), alt=alt)
  if variants:
    details["video"] = {
      **_known(durationMs=duration),
      "variants": [
        {
          "url": variant["url"],
          "type": variant["content_type"],
          **({"bitrate": variant[bitrate]} if bitrate in variant else {}),
        }
        for variant in variants
      ],
    }
  return details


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
    details = _media_details(
      raw,
      raw.get("alt_text"),
      raw.get("variants"),
      bitrate="bit_rate",
      duration=raw.get("duration_ms"),
    )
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
      post.update(
        _provider_counts(
          metrics,
          observed_at,
          likes=metrics.get("like_count"),
          views=metrics.get("impression_count"),
        )
      )
    posts.append(post)
  return TwitterBatch.model_validate({"posts": posts, "media": media})


def _twikit_archive(
  tweets: typing.Iterable[twikit.Tweet], observed_at: str
) -> TwitterBatch:
  posts: dict[str, dict[str, object]] = {}
  media: dict[str, dict[str, object]] = {}

  def collect(tweet: twikit.Tweet) -> None:
    if tweet.id in posts:
      return
    post: dict[str, object] = {
      "id": tweet.id,
      "authorId": tweet.user.id,
      "createdAt": _instant(tweet.created_at_datetime),
    }
    posts[tweet.id] = post
    if tweet.retweeted_tweet is not None:
      post["repostOf"] = tweet.retweeted_tweet.id
      collect(tweet.retweeted_tweet)
      return
    post["text"] = {"text": html.unescape(tweet.full_text)}
    if tweet.in_reply_to:
      post["replyTo"] = {"postId": tweet.in_reply_to}
    conversation_id = tweet._legacy.get("conversation_id_str")
    if conversation_id and conversation_id != tweet.id:
      post["conversationId"] = conversation_id
    if tweet.quote is not None:
      post["quote"] = {"postId": tweet.quote.id}
      collect(tweet.quote)
    if tweet.lang:
      post["lang"] = tweet.lang
    post.update(
      _provider_counts(
        tweet._legacy, observed_at, likes=tweet._legacy.get("favorite_count")
      )
    )
    attached = []
    for item in tweet.media:
      kind = _MEDIA_KINDS.get(item.type)
      if kind is None or not item.id or not item.media_url:
        continue
      info = item._data.get("video_info") or {}
      details = _media_details(
        item._data.get("original_info") or {},
        item._data.get("ext_alt_text"),
        info.get("variants"),
        bitrate="bitrate",
        duration=info.get("duration_millis"),
      )
      media[item.id] = {"id": item.id, "type": kind, "url": item.media_url, **details}
      attached.append(item.id)
    if attached:
      post["mediaIds"] = attached

  for tweet in tweets:
    collect(tweet)
  return TwitterBatch.model_validate(
    {"posts": list(posts.values()), "media": list(media.values())}
  )


class TwitterAPI(abc.ABC):
  """Official requests follow their authorization. Twikit shares one active session."""

  SINGLETON: typing.ClassVar[TwikitAPI | None] = None

  @classmethod
  async def close_singleton(cls) -> None:
    """Close and forget the singleton so a later enable gets a fresh client."""
    singleton = cls.SINGLETON
    if singleton is None:
      return
    await singleton.close()
    cls.SINGLETON = None

  @classmethod
  async def new(
    cls,
    *,
    expected_authorization_id: str | None = None,
  ) -> "TwitterAPI":
    config = Extension.get_config()
    if config.backend == "official":
      return await OfficialAPI.from_extension(
        expected_authorization_id=expected_authorization_id
      )
    if cls.SINGLETON is None:
      cls.SINGLETON = TwikitAPI(
        email=config.email,
        username=config.username,
        password=config.password,
        totp_secret=config.totp_secret,
        language=config.api_language,
        proxy=config.proxy,
      )
    return cls.SINGLETON

  async def close(self) -> None: ...

  @property
  @abc.abstractmethod
  def user_handle(self) -> str: ...

  @property
  @abc.abstractmethod
  def user_id(self) -> str: ...

  async def get_authenticated_user_id(self) -> str:
    """Resolve this client's actor only when a selected Bookmark write needs it."""
    return TwitterIdentity(id=self.user_id).id

  @abc.abstractmethod
  async def get_bookmarks(
    self, max_results: int = 20, page: str | None = None
  ) -> TwitterAPIResult: ...


class OfficialAPI(TwitterAPI):
  """Official Twitter API client."""

  rate_limit_reset: typing.ClassVar[dict[str, int]] = {}

  def __init__(  # noqa: PLR0913
    self,
    client_id: str,
    client_secret: str,
    *,
    token: Mapping[str, object] | None = None,
    user_id: str,
    user_handle: str,
    authorization_id: str,
  ):
    self.__client_id = client_id
    self.__client_secret = client_secret
    # Older callers supplied a snapshot. Read the current token at request time.
    del token
    self.__user_id = user_id
    self.__user_handle = user_handle
    self.__authorization_id = authorization_id

  @classmethod
  async def from_extension(
    cls,
    *,
    expected_authorization_id: str | None = None,
  ) -> OfficialAPI:
    state = await Extension.get_state_async()
    config = Extension.get_config()
    account = state.connected_account(config)
    if account is None:
      raise TwitterSetupConflict("Twitter account is not connected")
    if (
      expected_authorization_id is not None
      and account.authorization_id != expected_authorization_id
    ):
      raise TwitterSetupConflict("Twitter authorization changed before collection")
    return cls(
      config.client_id,
      config.client_secret,
      user_id=account.user_id,
      user_handle=account.handle,
      authorization_id=account.authorization_id,
    )

  @property
  def user_handle(self) -> str:
    if self.__user_handle is None:
      raise ValueError("User handle is not set. Please authorize first.")
    return self.__user_handle

  @property
  def user_id(self) -> str:
    if self.__user_id is None:
      raise ValueError("User ID is not set. Please authorize first.")
    return self.__user_id

  async def _client(self) -> httpx.AsyncClient:
    latest = await Extension.get_state_async()
    account = latest.connected_account(Extension.get_config())
    if account is None or account.authorization_id != self.__authorization_id:
      raise TwitterSetupConflict("Twitter authorization changed before provider access")
    request_token = dict(account.token)

    async def update_token(token: Mapping[str, object], **_: object) -> None:
      def update(state: TwitterExtensionState) -> TwitterExtensionState:
        if (
          state.account is None or state.account.authorization_id != self.__authorization_id
        ):
          raise TwitterSetupConflict("Twitter authorization changed during refresh")
        if state.account.token != request_token:
          raise TwitterSetupConflict("Twitter token changed during refresh")
        state.account.token = dict(token)
        return state

      await Extension.mutate_state_async(update)

    client = AsyncOAuth2Client(
      client_id=self.__client_id,
      client_secret=self.__client_secret,
      token=dict(request_token),
      token_endpoint=TOKEN_URL,
      token_endpoint_auth_method="client_secret_basic",
      update_token=update_token,
      timeout=10,
    )
    return typing.cast(httpx.AsyncClient, client)

  async def _request(
    self,
    method: str,
    endpoint: str,
    *,
    path_params: Mapping[str, str] | None = None,
    query: Mapping[str, str | int] | None = None,
  ) -> dict:
    def require_reconnect(state: TwitterExtensionState) -> TwitterExtensionState:
      if state.account and state.account.authorization_id == self.__authorization_id:
        state.account.reconnect_required = True
      return state

    url = "https://api.x.com/2" + endpoint.format(**(path_params or {}))
    for _ in range(4):
      if (reset := self.rate_limit_reset.get(endpoint)) is not None:
        await asyncio.sleep(max(0, reset - get_timestamp() + 5))
        self.rate_limit_reset.pop(endpoint, None)
      async with await self._client() as client:
        try:
          response = await client.request(method, url, params=query)
          if response.status_code == 429:
            if value := response.headers.get("x-rate-limit-reset"):
              self.rate_limit_reset[endpoint] = int(value)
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

  async def get_user(self) -> tuple[str, str]:
    """Refresh the account identity cached by this client."""
    user_info = await self._request("GET", "/users/me")
    user_id = user_info.get("data", {}).get("id")
    if not user_id:
      raise ValueError("Failed to get user ID from Twitter API.")
    user_handle = user_info.get("data", {}).get("username")
    if not user_handle:
      raise ValueError("Failed to get user handle from Twitter API.")

    self.__user_id = user_id
    self.__user_handle = user_handle
    return user_id, user_handle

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
    actor_id = TwitterIdentity(id=self.user_id).id
    res = await self._request(
      "GET",
      "/users/{id}/bookmarks",
      path_params={"id": actor_id},
      query=bookmarks_query,
    )
    batch = _official_archive(res.get("data", []), res.get("includes", {}), _observed_at())
    return TwitterAPIResult(
      next_page=res.get("meta", {}).get("next_token"),
      previous_page=res.get("meta", {}).get("previous_token"),
      batch=batch,
      primary_post_ids=tuple(post["id"] for post in res.get("data", ())),
      bookmark_user_id=actor_id,
    )


class TwikitAPI(TwitterAPI):
  """Twikit API client."""

  DATA_DIRECTORY = Path("data/extensions/twitter")
  COOKIES_FILE = DATA_DIRECTORY / "twikit_cookies.json"

  @classmethod
  def _prepare_data_directory(cls) -> None:
    cls.DATA_DIRECTORY.mkdir(parents=True, exist_ok=True)

  def __init__(  # noqa: PLR0913
    self,
    email: str,
    username: str,
    password: str,
    totp_secret: str | None = None,
    language: str | None = None,
    proxy: str | None = None,
  ):
    """
    :param language: The language code to use in API requests.
        Keep the same with your daily use of Twitter.
    """
    if not language:
      language = "en-US"
    self._client = twikit.Client(language=language, proxy=proxy)
    self._email = email
    self._username = username
    self._password = password
    self._totp_secret = totp_secret
    self._login_lock = asyncio.Lock()
    self._session_ready = False

  async def close(self) -> None:
    if self._session_ready:
      # If persistence fails the host retains the live client and can retry shutdown.
      self._prepare_data_directory()
      with TemporaryDirectory(dir=self.DATA_DIRECTORY) as directory:
        saved = Path(directory) / self.COOKIES_FILE.name
        saved.touch(mode=0o600)
        self._client.save_cookies(str(saved))
        saved.replace(self.COOKIES_FILE)
    await self._client.http.aclose()

  @property
  def user_handle(self) -> str:
    return self._username

  @property
  def user_id(self) -> str:
    if not self._client._user_id:
      raise ValueError("User ID is not set. Please login first.")
    return self._client._user_id

  async def _login(self) -> None:
    self._prepare_data_directory()
    await self._client.login(
      auth_info_1=self._email,
      auth_info_2=self._username,
      password=self._password,
      totp_secret=self._totp_secret,
      cookies_file=str(self.COOKIES_FILE),
    )

  async def get_authenticated_user_id(self) -> str:
    return TwitterIdentity(id=await self._client.user_id()).id

  async def get_bookmarks(
    self, max_results: int = 20, page: str | None = None
  ) -> TwitterAPIResult:
    # A cookie login can succeed without looking up the actor.
    async with self._login_lock:
      if not self._session_ready:
        await self._login()
        self._session_ready = True
    res = await self._client.get_bookmarks(count=max_results, cursor=page)
    return TwitterAPIResult(
      next_page=res.next_cursor,
      previous_page=res.previous_cursor,
      batch=_twikit_archive(res, _observed_at()),
      primary_post_ids=tuple(tweet.id for tweet in res),
    )
