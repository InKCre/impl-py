"""Provider-bound identities cannot be recovered from authors or current config.

These offline adapter regressions substitute provider I/O, not identity logic.
PostgreSQL collect/backfill journeys separately prove the persisted consequences.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from extensions.twitter.api import OfficialAPI, TwikitAPI


async def test_official_bookmark_actor_is_the_request_account(monkeypatch):
  client = OfficialAPI(
    "app", "secret", token={}, user_id="123", user_handle="account_a", authorization_id="a"
  )

  cursor = "next"
  post = {"id": "5", "author_id": "7", "text": "body", "created_at": "2026-09-08T01:02:03Z"}

  def bookmarks(request: httpx.Request):
    assert request.method == "GET" and request.url.path == "/2/users/123/bookmarks"
    params = request.url.params
    assert "user.fields" not in params and "author_id" not in params["expansions"]
    assert "author_id" in params["tweet.fields"]
    assert params["pagination_token"] == cursor
    return httpx.Response(
      200,
      json={
        "data": [post],
        "includes": {"users": [{"id": "7", "description": "irrelevant profile"}]},
      },
    )

  limited = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(429)))
  retry = httpx.AsyncClient(transport=httpx.MockTransport(bookmarks))
  monkeypatch.setattr(client, "_client", AsyncMock(side_effect=[limited, retry]))
  result = await client.get_bookmarks(page=cursor)
  assert limited.is_closed and retry.is_closed
  assert result.bookmark_user_id == "123"
  assert result.primary_post_ids == ("5",)
  assert result.batch.posts[0].authorId == "7"
  assert result.batch.users == []


@pytest.mark.parametrize("resolve_actor", [False, True])
async def test_twikit_cookie_page_does_not_require_actor_resolution(
  monkeypatch, tmp_path, resolve_actor
):
  cookies = tmp_path / "cookies.json"
  cookies.write_text(json.dumps({"auth_token": "test-only", "ct0": "test-only"}))
  monkeypatch.setattr(TwikitAPI, "DATA_DIRECTORY", tmp_path)
  monkeypatch.setattr(TwikitAPI, "COOKIES_FILE", cookies)
  client = TwikitAPI(email="configured@example.org", username="not_the_actor", password="x")
  settings = AsyncMock(
    return_value=({"screen_name": "actual"}, None),
    side_effect=None if resolve_actor else RuntimeError("identity unavailable"),
  )
  lookup = AsyncMock(return_value=SimpleNamespace(id="123"))
  monkeypatch.setattr(client._client, "get_user_by_screen_name", lookup)
  monkeypatch.setattr(client._client.v11, "settings", settings)
  bookmarks = AsyncMock(return_value=({}, None))
  monkeypatch.setattr(client._client.gql, "bookmarks", bookmarks)

  try:
    result = await client.get_bookmarks()
    assert result.primary_post_ids == ()
    assert result.bookmark_user_id is None
    bookmarks.assert_awaited_once()
    client._client.http.cookies.set("session-marker", "updated")
    await client.get_bookmarks(page="next")
    settings.assert_not_awaited()
    lookup.assert_not_awaited()
    if resolve_actor:
      assert await client.get_authenticated_user_id() == "123"
      lookup.assert_awaited_once_with("actual")
    assert client.user_handle == "not_the_actor"
  finally:
    await client.close()
  assert client._client.http.is_closed
  assert json.loads(cookies.read_bytes())["session-marker"] == "updated"
