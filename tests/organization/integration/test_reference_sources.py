"""Resolve an X post through GitHub without making either Source synchronize."""

import json
import uuid
from unittest.mock import AsyncMock

import pytest

from extensions.github import stars
from extensions.github.resolver import GitHubRepositoryResolver
from extensions.github.schema import GitHubAccount, GitHubRepository, GitHubRepositoryFact
from extensions.twitter.resolver import POST_RESOLVER
from inkcre_core.business.organization.references import expand_references
from inkcre_core.business.source import SourceManager, materials
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm

pytestmark = pytest.mark.database


def test_twitter_to_github_without_star_membership(async_runner, monkeypatch):
  owner = "Team" + uuid.uuid4().hex[:8]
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

  fact = GitHubRepositoryFact(
    repository=repository("New"),
    owner=GitHubAccount(
      node_id=owner, kind="organization", login=owner, url=f"https://github.com/{owner}"
    ),
  )
  fetch = AsyncMock(return_value=fact)
  monkeypatch.setattr(stars.GitHubGraphQLAdapter, "fetch_repository", fetch)
  public = AsyncMock(side_effect=AssertionError("unexpected HTTP"))
  monkeypatch.setattr(materials, "fetch_webpage", public)
  source_type = f"{stars.Source.__module__}.{stars.Source.__qualname__}"

  async def journey():
    await SourceManager.sync_source_types_async({source_type: stars.Source})
    config = {"github_token": "fixture"}
    source = await SourceManager.create(source_type, config=config)
    assert source.id is not None
    stored = []
    try:
      async with graph_uow() as uow:
        known = await uow.blocks.create(
          GitHubRepositoryResolver.create_block(repository("Known"))
        )
        post = await uow.blocks.create(
          BlockForm(
            resolver=POST_RESOLVER,
            content=json.dumps(
              {
                "id": "123",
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
        )
        assert post.id and known.id
        stored.extend((known.id, post.id))
      assert [i["url"] for i in await expand_references(post.id)] == [first, second]
      (reused,) = await expand_references(post.id, collect=True, urls=[first])
      assert reused["original"] == known.id
      fetch.assert_not_awaited()
      (result,) = await expand_references(
        post.id, collect=True, urls=[second], source_id=source.id
      )
      fetched = result["original"]
      stored.append(fetched)
      fetch.assert_awaited_once_with(owner, "New")
      assert await stars.Source.find_reference(second) == fetched
      assert await expand_references(post.id, collect=True) == [reused, result]
      fetch.assert_awaited_once()
      public.assert_not_awaited()
      after = await SourceManager.get(source.id)
      assert after and after.state == source.state and after.block == source.block
      async with graph_uow() as uow:
        edges = await uow.relations.get_outgoing_many(stored)
        assert {(e.from_block_id, e.to_block_id) for e in edges} == {
          (post.id, known.id),
          (post.id, fetched),
        }
        assert all(json.loads(e.content)["type"] == "material reference" for e in edges)
    finally:
      await SourceManager.delete(source.id)
      async with graph_uow() as uow:
        for block_id in reversed(stored):
          await uow.blocks.delete(block_id)

  async_runner.run(journey())
