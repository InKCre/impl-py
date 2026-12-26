import json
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


def _repository_payload():
  return {
    "id": "repository-node",
    "databaseId": 126,
    "nameWithOwner": "Owner/Project",
    "description": "Updates are recorded on the repository",
    "url": "https://github.com/Owner/Project",
    "isPrivate": False,
    "isArchived": False,
    "repositoryTopics": {"nodes": []},
    "owner": {
      "__typename": "Organization",
      "id": "owner-node",
      "login": "Owner",
      "url": "https://github.com/Owner",
    },
  }


@pytest.mark.anyio
async def test_repository_lookup_requests_only_the_named_project():
  def reply(request):
    assert str(request.url) == "https://api.github.com/graphql"
    payload = json.loads(request.content)
    assert payload["variables"] == {"owner": "Owner", "name": "Project"}
    assert "followRenames: false" in payload["query"]
    assert "viewer" not in payload["query"]
    return httpx.Response(200, json={"data": {"repository": _repository_payload()}})

  async with httpx.AsyncClient(
    base_url="https://api.github.com", transport=httpx.MockTransport(reply)
  ) as client:
    fact = await GitHubGraphQLAdapter("fixture", client=client).fetch_repository(
      "Owner", "Project"
    )
    assert fact and fact.repository.node_id == "repository-node"
    assert fact.repository.name_with_owner == "Owner/Project"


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
def test_fetch_reference_reports_missing_repository(monkeypatch, async_runner, payload):
  async def collect():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(
      base_url="https://api.github.com", transport=transport
    ) as client:
      monkeypatch.setattr(
        stars,
        "GitHubGraphQLAdapter",
        lambda token: GitHubGraphQLAdapter(token, client=client),
      )
      source = stars.Source(7)
      monkeypatch.setattr(
        source,
        "get_config",
        AsyncMock(return_value=GitHubSourceConfig(github_token="fixture")),
      )
      with pytest.raises(
        ValueError, match="GitHub repository Owner/Missing is unavailable"
      ):
        await source.fetch_reference("https://github.com/Owner/Missing")

  async_runner.run(collect())


def test_fetch_reference_validates_url_before_loading_config(monkeypatch, async_runner):
  source = stars.Source(7)
  config = AsyncMock()
  monkeypatch.setattr(source, "get_config", config)
  url = "https://github.com/owner/repo/issues/12"
  with pytest.raises(ValueError, match="Expected a GitHub repository homepage"):
    async_runner.run(source.fetch_reference(url))
  config.assert_not_awaited()
  with pytest.raises(ValueError, match="Expected a GitHub repository homepage"):
    async_runner.run(stars.Source.find_reference(url))


def test_fetch_repository_preserves_other_graphql_errors(async_runner):
  async def collect():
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
        await GitHubGraphQLAdapter("fixture", client=client).fetch_repository(
          "Owner", "Repo"
        )

  async_runner.run(collect())
