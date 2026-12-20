from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from extensions.github import stars
from extensions.github.adapter import GitHubGraphQLAdapter, GitHubGraphQLError
from extensions.github.resolver import REPOSITORY_RESOLVER_ID, GitHubRepositoryResolver
from extensions.github.schema import GitHubRepository, GitHubSourceConfig
from inkcre_core.schemas.info_base.block import BlockModel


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


def test_find_reference_is_exact_and_read_only(monkeypatch, async_runner):
  blocks = SimpleNamespace(
    find_json_field_many=AsyncMock(return_value=(SimpleNamespace(id=12),))
  )

  @asynccontextmanager
  async def read_graph():
    yield SimpleNamespace(blocks=blocks)

  monkeypatch.setattr(stars, "graph_uow", read_graph)
  url = "https://github.com/oWnEr/Project/?utm_source=mail#readme"
  assert async_runner.run(stars.Source.find_reference(url)) == 12
  blocks.find_json_field_many.assert_awaited_once_with(
    (REPOSITORY_RESOLVER_ID,),
    "name_with_owner",
    ("oWnEr/Project",),
    case_sensitive=False,
  )
  blocks.find_json_field_many.return_value = ()
  assert async_runner.run(stars.Source.find_reference(url)) is None
  blocks.find_json_field_many.return_value = (SimpleNamespace(id=5), SimpleNamespace(id=12))
  with pytest.raises(ValueError, match="Multiple GitHub repository Blocks"):
    async_runner.run(stars.Source.find_reference(url))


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


def test_fetch_reference_saves_only_the_native_repository(monkeypatch, async_runner):
  source_config = GitHubSourceConfig(github_token="fixture")
  old_repository = GitHubRepository(
    node_id="repository-node",
    name_with_owner="Owner/FormerName",
    url="https://github.com/Owner/FormerName",
    is_private=False,
    is_archived=False,
  )
  existing = BlockModel.model_validate(
    GitHubRepositoryResolver.create_block(old_repository), update={"id": 32}
  )
  submitted = []

  async def create_many(forms):
    submitted.extend(forms)
    return (existing,)

  blocks = SimpleNamespace(
    acquire_transaction_lock=AsyncMock(),
    find_json_field_many=AsyncMock(return_value=()),
    create_many=AsyncMock(side_effect=create_many),
    save_many=AsyncMock(),
  )

  @asynccontextmanager
  async def write_source():
    yield SimpleNamespace(graph=SimpleNamespace(blocks=blocks))

  def reply(request):
    assert str(request.url) == "https://api.github.com/graphql"
    assert request.headers["Authorization"] == "Bearer fixture"
    payload = json.loads(request.content)
    assert payload["variables"] == {"owner": "Owner", "name": "Project"}
    assert (
      "repository(owner: $owner, name: $name, followRenames: false)" in payload["query"]
    )
    assert "viewer" not in payload["query"]
    return httpx.Response(200, json={"data": {"repository": _repository_payload()}})

  async def collect():
    async with httpx.AsyncClient(
      base_url="https://api.github.com",
      headers={"Authorization": "Bearer fixture"},
      transport=httpx.MockTransport(reply),
    ) as client:
      source = stars.Source(7)
      monkeypatch.setattr(source, "get_config", AsyncMock(return_value=source_config))

      def adapter(token):
        assert token == source_config.github_token
        return GitHubGraphQLAdapter(token, client=client)

      monkeypatch.setattr(stars, "GitHubGraphQLAdapter", adapter)
      monkeypatch.setattr(stars, "source_uow", write_source)
      url = "https://github.com/Owner/Project/?utm_source=newsletter"
      assert await source.fetch_reference(url) == 32
      blocks.find_json_field_many.assert_awaited_once_with(
        (REPOSITORY_RESOLVER_ID,), "node_id", ("repository-node",)
      )
      (form,) = submitted
      assert form.resolver == REPOSITORY_RESOLVER_ID
      assert GitHubRepository.model_validate_json(form.content).name_with_owner == (
        "Owner/Project"
      )
      blocks.find_json_field_many.return_value = (existing,)
      assert await source.fetch_reference(url) == 32
      blocks.create_many.assert_awaited_once()
      assert list(blocks.save_many.await_args.args[0]) == [existing]
      assert GitHubRepository.model_validate_json(existing.content).name_with_owner == (
        "Owner/Project"
      )
      assert blocks.acquire_transaction_lock.await_count == 2

  async_runner.run(collect())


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
