from unittest.mock import AsyncMock

import httpx
import pytest

from extensions.github import stars
from extensions.github.adapter import GitHubGraphQLAdapter, GitHubGraphQLError
from extensions.github.schema import GitHubSourceConfig


@pytest.mark.parametrize(
  "url",
  [
    "https://github.com/Owner/project",
    "https://GITHUB.com/Team-Name/project.v2_1/?utm_source=mail#readme",
    "http://github.com/Owner/project#readme",
  ],
)
def test_recognizes_repository_homepage(url):
  assert stars.Source.accepts_reference(url)


@pytest.mark.parametrize(
  "url",
  [
    "https://github.com/owner",
    "https://github.com/owner/repo/issues/1",
    "https://github.com/owner/repo.git",
    "https://github.com/owner/..",
    "https://github.com/owner/%2Frepo",
    "https://github.example/owner/repo",
    "https://github.com.example.org/owner/repo",
    "https://github.com@example.org/owner/repo",
    "https://name@github.com/owner/repo",
    "https://github.com:1234/owner/repo",
    "https://raw.githubusercontent.com/owner/repo",
    "ftp://github.com/owner/repo",
  ],
)
def test_rejects_non_repository_urls(url):
  assert not stars.Source.accepts_reference(url)


@pytest.mark.parametrize(
  "payload",
  [
    {"data": {"repository": None}},
    {
      "data": {"repository": None},
      "errors": [{"type": "NOT_FOUND", "path": ["repository"], "message": "Unavailable"}],
    },
  ],
)
async def test_fetch_reference_reports_missing_repository(monkeypatch, payload):

  async def send(_client, request, **kwargs):
    return httpx.Response(200, json=payload, request=request)

  monkeypatch.setattr(httpx.AsyncClient, "send", send)
  source = stars.Source(7)
  monkeypatch.setattr(
    source,
    "get_config",
    AsyncMock(return_value=GitHubSourceConfig(github_token="fixture")),
  )
  with pytest.raises(ValueError, match="GitHub repository Owner/Missing is unavailable"):
    await source.fetch_reference("https://github.com/Owner/Missing")


async def test_fetch_reference_validates_url_before_loading_config(monkeypatch):
  source = stars.Source(7)
  config = AsyncMock()
  monkeypatch.setattr(source, "get_config", config)
  url = "https://github.com/owner/repo/issues/12"
  with pytest.raises(ValueError, match="Expected a GitHub repository homepage"):
    await source.fetch_reference(url)
  config.assert_not_awaited()
  with pytest.raises(ValueError, match="Expected a GitHub repository homepage"):
    await stars.Source.find_reference(url)


@pytest.fixture
async def github():
  payload = {}
  transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
  async with httpx.AsyncClient(
    base_url="https://api.github.com", transport=transport
  ) as client:
    yield GitHubGraphQLAdapter("fixture", client=client), payload


async def test_fetch_repository_preserves_other_graphql_errors(github):
  adapter, payload = github
  payload.update(
    data={"repository": None},
    errors=[{"type": "FORBIDDEN", "path": ["repository"], "message": "Forbidden"}],
  )
  with pytest.raises(GitHubGraphQLError, match="Forbidden"):
    await adapter.fetch_repository("Owner", "Repo")


async def test_empty_stars_are_authoritative_only_after_complete_pagination(github):
  adapter, payload = github
  page = {
    "nodes": [],
    "pageInfo": {"hasNextPage": False, "endCursor": None},
    "isOverLimit": False,
    "totalCount": 0,
  }
  viewer = {
    "node_id": "viewer",
    "login": "me",
    "url": "https://github.com/me",
    "page": page,
  }
  payload["data"] = {"parent": viewer}
  assert not (await adapter.fetch_snapshot()).starred_repository_node_ids
  page["isOverLimit"] = True
  with pytest.raises(GitHubGraphQLError):
    await adapter.fetch_snapshot()
  page.update(isOverLimit=False, totalCount=1)
  with pytest.raises(GitHubGraphQLError):
    await adapter.fetch_snapshot()
