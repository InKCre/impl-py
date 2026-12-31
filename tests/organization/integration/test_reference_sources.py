"""Resolve an X post through GitHub without making either Source synchronize."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from extensions.github import stars
from extensions.github.resolver import GitHubRepositoryResolver
from extensions.github.schema import GitHubRepository
from extensions.twitter.resolver import POST_RESOLVER
from inkcre_core.business.organization.references import expand_references
from inkcre_core.business.source import SourceManager, materials
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm

pytestmark = pytest.mark.database


@pytest.fixture
def github_requests(monkeypatch):
  requests = []

  async def send(_client, request, **kwargs):
    assert str(request.url) == "https://api.github.com/graphql"
    assert request.headers["Authorization"] == "Bearer fixture"
    payload = json.loads(request.content)
    assert "viewer" not in payload["query"] and "followRenames: false" in payload["query"]
    requests.append(payload["variables"])
    name = payload["variables"]["name"]
    project = {
      "node_id": "repository-node",
      "name_with_owner": f"Team/{name}",
      "url": f"https://github.com/Team/{name}",
      "is_private": False,
      "is_archived": False,
      "repositoryTopics": {"nodes": []},
      "owner": {
        "__typename": "Organization",
        "node_id": "Team",
        "login": "Team",
        "url": "https://github.com/Team",
      },
    }
    return httpx.Response(200, request=request, json={"data": {"repository": project}})

  monkeypatch.setattr(httpx.AsyncClient, "send", send)
  return requests


async def test_twitter_to_github_without_star_membership(
  monkeypatch, empty_graph, github_requests
):
  owner = "Team"
  first = f"https://github.com/{owner.lower()}/Known#readme"
  second = f"https://github.com/{owner}/New"

  def repository(name):
    return GitHubRepository(
      node_id=f"{owner}-{name}",
      name_with_owner=f"{owner}/{name}",
      url=f"https://github.com/{owner}/{name}",
      is_private=False,
      is_archived=False,
    )

  public = AsyncMock(side_effect=AssertionError("unexpected HTTP"))
  monkeypatch.setattr(materials, "fetch_webpage", public)
  source_type = f"{stars.Source.__module__}.{stars.Source.__qualname__}"

  await SourceManager.sync_source_types_async({source_type: stars.Source})
  config = {"github_token": "fixture"}
  source = await SourceManager.create(source_type, config=config)
  assert source.id is not None

  def post_form(post_id: str):
    return BlockForm(
      resolver=POST_RESOLVER,
      content=json.dumps(
        {
          "id": post_id,
          "authorId": "456",
          "createdAt": "2026-01-01T00:00:00Z",
          "text": {
            "text": "A B",
            "entities": [
              {"type": "url", "range": [0, 1], "expanded": first},
              {"type": "url", "range": [2, 3], "expanded": second},
            ],
          },
        }
      ),
    )

  async with graph_uow() as uow:
    known = await uow.blocks.create(
      GitHubRepositoryResolver.create_block(repository("Known"))
    )
    post = await uow.blocks.create(post_form("123"))
    assert post.id and known.id
  assert [i["url"] for i in await expand_references(post.id)] == [first, second]
  (reused,) = await expand_references(post.id, collect=True, urls=[first])
  assert reused["original"] == known.id
  assert not github_requests
  assert await stars.Source.find_reference(second) is None
  (result,) = await expand_references(
    post.id, collect=True, urls=[second], source_id=source.id
  )
  fetched = result["original"]
  assert await stars.Source.find_reference(second) == fetched
  assert await expand_references(post.id, collect=True) == [reused, result]
  assert github_requests == [{"owner": owner, "name": "New"}]
  public.assert_not_awaited()
  after = await SourceManager.get(source.id)
  assert after and after.state == source.state and after.block == source.block
  async with graph_uow() as uow:
    edges = await uow.relations.get_outgoing_many([known.id, post.id, fetched])
    assert {(e.from_block_id, e.to_block_id) for e in edges} == {
      (post.id, known.id),
      (post.id, fetched),
    }
    assert all(json.loads(e.content)["type"] == "material reference" for e in edges)

  # A rename preserves the node ID. A conflicting name alone cannot pick a winner.
  renamed = f"https://github.com/{owner}/Renamed"
  assert await stars.Source(source.id).fetch_reference(renamed) == fetched
  assert await stars.Source.find_reference(second) is None
  assert await stars.Source.find_reference(renamed) == fetched

  # The same URL on a different post is not evidence of the same repository.
  async with graph_uow() as uow:
    later = await uow.blocks.create(post_form("124"))
    assert later.id
  (unknown,) = await expand_references(later.id, collect=True, urls=[second])
  assert unknown["status"] == "unsupported"
  async with graph_uow() as uow:
    replacement = await uow.blocks.create(
      GitHubRepositoryResolver.create_block(repository("New"))
    )
  (current,) = await expand_references(later.id, collect=True, urls=[second])
  assert current["original"] == replacement.id != fetched
  assert await expand_references(post.id, collect=True) == [reused, result]
  public.assert_not_awaited()
  assert len(github_requests) == 2

  async with graph_uow() as uow:
    await uow.blocks.create(GitHubRepositoryResolver.create_block(repository("Renamed")))
  with pytest.raises(ValueError, match="Multiple"):
    await stars.Source.find_reference(renamed)
