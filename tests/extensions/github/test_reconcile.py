"""Check GitHub identity and ownership against real, mixed PostgreSQL graphs."""

import json
from uuid import uuid4

import pytest

from app.business.source import SourceManager
from app.persistence.source.uow import source_uow
from app.schemas.info_base.block import BlockForm
from app.schemas.source import SourceModel, SourceUpdateForm
from app.schemas.info_base.relation import RelationCreateForm
from extensions.github.reconcile import GitHubGraphReconciler, GitHubSourceBindingError
from extensions.github.resolver import (
  ACCOUNT_RESOLVER_ID,
  GitHubAccountResolver,
  GitHubGraphIntegrityError,
)
from extensions.github.schema import (
  GitHubAccount,
  GitHubList,
  GitHubListFact,
  GitHubRepository,
  GitHubRepositoryFact,
  GitHubSnapshot,
)
from extensions.github.stars import Source

pytestmark = pytest.mark.database


def _account() -> GitHubAccount:
  return GitHubAccount(
    node_id=uuid4().hex, kind="user", login="viewer", url="https://example.org"
  )


@pytest.fixture
def source(async_runner):
  async_runner.run(SourceManager.sync_source_types_async())
  return SourceModel(type=f"{Source.__module__}.{Source.__qualname__}", config={}, state={})


def test_replay_preserves_foreign_edges_and_retires_previous_lists(
  async_runner, source, monkeypatch, sql_reads
):
  monkeypatch.setattr("extensions.github.reconcile._WRITE_BATCH_SIZE", 2)
  viewer, owner = _account(), _account()

  async def journey():
    # Node IDs are scoped by resolver. These three IDs may coincide.
    repo = GitHubRepository(
      node_id=viewer.node_id,
      name_with_owner="org/r",
      url="https://example.org/r",
      is_private=False,
      is_archived=False,
    )
    group = GitHubList(node_id=viewer.node_id, name="Work", slug="work", is_private=True)
    snapshot = GitHubSnapshot(
      account=viewer,
      repositories=(GitHubRepositoryFact(repository=repo, owner=owner),),
      starred_repository_node_ids=(repo.node_id,),
      lists=(GitHubListFact(list=group, repository_node_ids=(repo.node_id,)),),
    )
    async with source_uow() as uow:
      await uow.sources.save(source)
      assert source.id
      graph = uow.graph
      first = await GitHubGraphReconciler(uow).reconcile(source.id, snapshot)
      assert (first.blocks_created, first.relations_created) == (4, 5)
      assert source.block
      [collects] = await graph.relations.get(source.block, include_in=False)
      account = collects.to_block_id
      [star] = await graph.relations.get(account, content="stars")
      [owns] = await graph.relations.get(account, content="owns")
      project, folder = star.to_block_id, owns.to_block_id
      [owner_edge] = await graph.relations.get(project, content="owns")
      other = owner_edge.from_block_id
      foreign = await graph.relations.create(other, project, "stars")
      await graph.relations.create_many(
        RelationCreateForm(from_block_id=account, to_block_id=project, content="stars")
        for _ in range(300)
      )
      sql_reads.clear()
      replay = await GitHubGraphReconciler(uow).reconcile(source.id, snapshot)
      [read] = [sql for sql in sql_reads if "FROM inkcre.sources " in sql]
      assert "FOR UPDATE" in read
      assert (
        replay.blocks_updated,
        replay.relations_created,
        replay.relations_deleted,
      ) == (0, 0, 300)
      changed = GitHubSnapshot(
        account=viewer.model_copy(update={"login": "renamed"}),
        repositories=(GitHubRepositoryFact(repository=repo, owner=viewer),),
      )
      moved = await GitHubGraphReconciler(uow).reconcile(source.id, changed)
      assert (moved.blocks_updated, moved.relations_created, moved.relations_deleted) == (
        1,
        1,
        4,
      )
      edges = await graph.relations.get(project)
      assert {(e.from_block_id, e.content) for e in edges} == {
        (other, "stars"),
        (account, "owns"),
      }
      assert foreign.id in {e.id for e in edges}
      assert not await graph.relations.get(folder)
      await GitHubGraphReconciler(uow).reconcile(source.id, GitHubSnapshot(account=owner))

  async def verify_rollback():
    async with source_uow() as uow:
      assert not await uow.graph.blocks.find_json_field(
        ACCOUNT_RESOLVER_ID, "node_id", viewer.node_id
      )

  with pytest.raises(GitHubSourceBindingError):
    async_runner.run(journey())
  async_runner.run(verify_rollback())


def test_unrelated_corruption_after_a_batch_still_aborts_sync(async_runner, source):
  async def journey():
    async with source_uow() as uow:
      await uow.sources.save(source)
      assert source.id
      snapshot = GitHubSnapshot(account=_account())
      await GitHubGraphReconciler(uow).reconcile(source.id, snapshot)
      bad = BlockForm(resolver=ACCOUNT_RESOLVER_ID, content="{}")
      duplicate = GitHubAccountResolver.create_block(_account())
      await uow.graph.blocks.create(duplicate)
      await uow.graph.blocks.create_many(
        GitHubAccountResolver.create_block(_account()) for _ in range(300)
      )
      broken = await uow.graph.blocks.create(bad)
      with pytest.raises(GitHubGraphIntegrityError, match="malformed"):
        await GitHubGraphReconciler(uow).reconcile(source.id, snapshot)
      assert broken.id and await uow.graph.blocks.delete(broken.id)
      await uow.graph.blocks.create(duplicate)
      await GitHubGraphReconciler(uow).reconcile(source.id, snapshot)

  with pytest.raises(GitHubGraphIntegrityError, match="multiple Blocks"):
    async_runner.run(journey())


def test_source_anchor_follows_rename_between_read_and_lock(
  async_runner, source, sql_reads
):
  async def journey():
    async with source_uow() as uow:
      await uow.sources.save(source)
    assert source.id and source.block
    try:
      async with source_uow() as uow:
        old = await uow.sources.get(source.id)
        assert old and old.nickname is None
        patch = SourceUpdateForm(nickname="renamed")
        renamed = await SourceManager.update(source.id, patch)
        assert renamed.updated_at > source.updated_at
        anchor = await SourceManager.ensure_block_async(old, uow)
        assert json.loads(anchor.content)["nickname"] == "renamed"

      async with source_uow() as uow:
        anchor = await SourceManager.ensure_block_async(source, uow)
        assert anchor.id == source.block
        assert json.loads(anchor.content)["nickname"] == "renamed"
        anchor.content = "{}"
        await uow.graph.blocks.save(anchor)

      # An unchanged nickname still repairs a damaged anchor.
      sql_reads.clear()
      same = await SourceManager.update(source.id, patch)
      assert same.updated_at == renamed.updated_at
      [read] = [sql for sql in sql_reads if "FROM inkcre.sources " in sql]
      assert "FOR UPDATE" in read
      async with source_uow() as uow:
        repaired = await uow.graph.blocks.get(source.block)
        assert repaired and json.loads(repaired.content)["nickname"] == "renamed"

      sql_reads.clear()
      await Source(source.id).set_state({})
      assert len(sql_reads) == 1 and "FOR UPDATE" in sql_reads[0]
    finally:
      await SourceManager.delete(source.id)
      async with source_uow() as uow:
        await uow.graph.blocks.delete(source.block)

  async_runner.run(journey())
