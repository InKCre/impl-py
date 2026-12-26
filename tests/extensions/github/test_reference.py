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


async def test_fetch_repository_preserves_other_graphql_errors():

  transport = httpx.MockTransport(
    lambda request: httpx.Response(
      200,
      json={
        "data": {"repository": None},
        "errors": [{"type": "FORBIDDEN", "path": ["repository"], "message": "Forbidden"}],
      },
    )
  )
  async with httpx.AsyncClient(
    base_url="https://api.github.com", transport=transport
  ) as client:
    with pytest.raises(GitHubGraphQLError, match="Forbidden"):
      await GitHubGraphQLAdapter("fixture", client=client).fetch_repository("Owner", "Repo")
