from __future__ import annotations

from itertools import batched

import pydantic

from app.business.source import SourceManager
from app.schemas.info_base.block import BlockModel
from app.schemas.info_base.relation import RelationCreateForm, RelationModel
from app.persistence.source.uow import SourceUnitOfWork

from .resolver import (
  ACCOUNT_RESOLVER_ID,
  LIST_RESOLVER_ID,
  REPOSITORY_RESOLVER_ID,
  GitHubAccountResolver,
  GitHubGraphIntegrityError,
  GitHubListResolver,
  GitHubRepositoryResolver,
)
from .schema import (
  GitHubAccount,
  GitHubList,
  GitHubRepository,
  GitHubSnapshot,
  GitHubSourceState,
)


_GITHUB_WRITE_LOCK = "extensions.github.reconcile"


class GitHubSourceBindingError(RuntimeError):
  """A Source token resolved to another GitHub Account."""


class GitHubReconcileReport(pydantic.BaseModel):
  """Bounded observable effect summary for one complete snapshot."""

  model_config = pydantic.ConfigDict(extra="forbid")
  account: str
  stars: int
  lists: int
  memberships: int
  blocks_created: int = 0
  blocks_updated: int = 0
  relations_created: int = 0
  relations_deleted: int = 0


def _id(block: BlockModel) -> int:
  if block.id is None:  # pragma: no cover - database persistence invariant
    raise RuntimeError("Persisted GitHub Block has no ID")
  return block.id


type _Node = GitHubAccount | GitHubRepository | GitHubList
type _NodeIDs = dict[str, dict[str, int]]

_WRITE_BATCH_SIZE = 512
_RESOLVERS = {
  REPOSITORY_RESOLVER_ID: GitHubRepositoryResolver,
  ACCOUNT_RESOLVER_ID: GitHubAccountResolver,
  LIST_RESOLVER_ID: GitHubListResolver,
}


class GitHubGraphReconciler:
  """Own exact GitHub identity and current relation-set reconciliation."""

  def __init__(self, uow: SourceUnitOfWork):
    self.uow = uow
    self.blocks_created = 0
    self.blocks_updated = 0
    self.relations_created = 0
    self.relations_deleted = 0

  async def persist_repository(self, repository: GitHubRepository) -> int:
    """Save the repository itself with the same identity as a Stars snapshot."""
    nodes = await self._upsert_blocks(repository)
    return nodes[REPOSITORY_RESOLVER_ID][repository.node_id]

  async def reconcile(
    self, source_id: int, snapshot: GitHubSnapshot
  ) -> GitHubReconcileReport:
    source = await self.uow.sources.get(source_id, lock=True)
    if source is None:
      raise ValueError(f"Source {source_id} does not exist")
    state = GitHubSourceState.model_validate(source.state or {})
    if state.account_node_id not in (None, snapshot.account.node_id):
      raise GitHubSourceBindingError(
        "GitHub Source token resolves to a different Account; create another Source"
      )

    source_block_id = _id(await SourceManager.ensure_block_async(source, self.uow))
    nodes = await self._upsert_blocks(snapshot)
    await self._reconcile_relations(source_block_id, snapshot, nodes)

    if state.account_node_id is None:
      state.account_node_id = snapshot.account.node_id
      source.state = state.model_dump(mode="json")
      await self.uow.sources.save(source)
    return GitHubReconcileReport(
      account=snapshot.account.login,
      stars=len(snapshot.starred_repository_node_ids),
      lists=len(snapshot.lists),
      memberships=sum(len(item.repository_node_ids) for item in snapshot.lists),
      blocks_created=self.blocks_created,
      blocks_updated=self.blocks_updated,
      relations_created=self.relations_created,
      relations_deleted=self.relations_deleted,
    )

  async def _upsert_blocks(self, data: GitHubSnapshot | GitHubRepository) -> _NodeIDs:
    blocks = self.uow.graph.blocks
    await blocks.acquire_transaction_lock(_GITHUB_WRITE_LOCK)
    pending: dict[str, dict[str, _Node]] = {resolver: {} for resolver in _RESOLVERS}
    nodes: _NodeIDs = {resolver: {} for resolver in _RESOLVERS}
    changed: list[tuple[BlockModel, str]] = []

    def observe(block: BlockModel) -> None:
      resolver = block.resolver
      try:
        node_id = (
          _RESOLVERS[resolver].content_model.model_validate_json(block.content).node_id
        )
      except (pydantic.ValidationError, TypeError, KeyError) as error:
        raise GitHubGraphIntegrityError(
          f"GitHub Block {_id(block)} has malformed canonical content"
        ) from error
      if node_id in nodes[resolver]:
        raise GitHubGraphIntegrityError(
          f"GitHub node {node_id!r} resolves to multiple Blocks"
        )
      nodes[resolver][node_id] = _id(block)
      if target := pending[resolver].pop(node_id, None):
        content = target.model_dump_json()
        if block.content != content or block.storage is not None:
          changed.append((block, content))

    if isinstance(data, GitHubRepository):
      pending[REPOSITORY_RESOLVER_ID][data.node_id] = data
      for block in await blocks.find_json_field_many(
        (REPOSITORY_RESOLVER_ID,), "node_id", (data.node_id,)
      ):
        observe(block)
    else:
      for fact in data.repositories:
        pending[REPOSITORY_RESOLVER_ID][fact.repository.node_id] = fact.repository
        pending[ACCOUNT_RESOLVER_ID][fact.owner.node_id] = fact.owner
      pending[ACCOUNT_RESOLVER_ID][data.account.node_id] = data.account
      for item in data.lists:
        pending[LIST_RESOLVER_ID][item.list.node_id] = item.list
      # A complete snapshot also validates unrelated identities before any writes.
      if hasattr(blocks, "scan_by_resolvers"):
        await blocks.scan_by_resolvers(tuple(_RESOLVERS), observe)
      else:
        for block in await blocks.get_by_resolvers(tuple(_RESOLVERS)):
          observe(block)

    for batch in batched(changed, _WRITE_BATCH_SIZE):
      for block, content in batch:
        block.content = content
        block.storage = None
      await blocks.save_many(block for block, _ in batch)
    self.blocks_updated += len(changed)
    for resolver, group in pending.items():
      for items in batched(group.items(), _WRITE_BATCH_SIZE):
        created = await blocks.create_many(
          _RESOLVERS[resolver].create_block(node) for _, node in items
        )
        self.blocks_created += len(created)
        for (node_id, _), block in zip(items, created, strict=True):
          nodes[resolver][node_id] = _id(block)
    return nodes

  async def _reconcile_relations(
    self, source: int, snapshot: GitHubSnapshot, nodes: _NodeIDs
  ) -> None:
    account = nodes[ACCOUNT_RESOLVER_ID][snapshot.account.node_id]
    repos = {
      fact.repository.node_id: nodes[REPOSITORY_RESOLVER_ID][fact.repository.node_id]
      for fact in snapshot.repositories
    }
    lists = {
      fact.list.node_id: nodes[LIST_RESOLVER_ID][fact.list.node_id]
      for fact in snapshot.lists
    }
    missing = {(source, account, "collects")}
    missing.update(
      (account, repos[key], "stars") for key in snapshot.starred_repository_node_ids
    )
    missing.update((account, target, "owns") for target in lists.values())
    missing.update(
      (lists[fact.list.node_id], repos[key], "contains")
      for fact in snapshot.lists
      for key in fact.repository_node_ids
    )
    missing.update(
      (
        nodes[ACCOUNT_RESOLVER_ID][fact.owner.node_id],
        repos[fact.repository.node_id],
        "owns",
      )
      for fact in snapshot.repositories
    )

    relations = self.uow.graph.relations
    accounts = set(nodes[ACCOUNT_RESOLVER_ID].values())
    repositories = set(nodes[REPOSITORY_RESOLVER_ID].values())
    known_lists = set(nodes[LIST_RESOLVER_ID].values())
    managed_lists = set(lists.values())
    if known_lists != managed_lists:
      previous = await relations.get(account, include_in=False, content="owns")
      managed_lists.update(
        edge.to_block_id for edge in previous if edge.to_block_id in known_lists
      )
    current_repos = set(repos.values())
    removed: list[int] = []

    def observe(edge: RelationModel) -> None:
      key = (edge.from_block_id, edge.to_block_id, edge.content)
      if key in missing:
        missing.remove(key)
      elif (
        (
          edge.content == "collects"
          and edge.from_block_id == source
          and edge.to_block_id in accounts
        )
        or (
          edge.content == "stars"
          and edge.from_block_id == account
          and edge.to_block_id in repositories
        )
        or (
          edge.content == "owns"
          and edge.from_block_id == account
          and edge.to_block_id in known_lists
        )
        or (
          edge.content == "contains"
          and edge.from_block_id in managed_lists
          and edge.to_block_id in repositories
        )
        or (
          edge.content == "owns"
          and edge.from_block_id in accounts
          and edge.to_block_id in current_repos
        )
      ):
        if edge.id is not None:
          removed.append(edge.id)
        self.relations_deleted += 1

    endpoints = {source, account} | managed_lists | current_repos
    contents = ("collects", "stars", "owns", "contains")
    if hasattr(relations, "scan_for_endpoints"):
      await relations.scan_for_endpoints(endpoints, contents=contents, visit=observe)
    else:
      for edge in await relations.get_for_endpoints(endpoints, contents=contents):
        observe(edge)
    await relations.delete_many(removed)
    for batch in batched(missing, _WRITE_BATCH_SIZE):
      await relations.create_many(
        RelationCreateForm(from_block_id=start, to_block_id=end, content=content)
        for start, end, content in batch
      )
    self.relations_created += len(missing)


__all__ = ["GitHubGraphReconciler", "GitHubReconcileReport", "GitHubSourceBindingError"]
