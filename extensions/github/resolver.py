from __future__ import annotations

import typing

from app.business.info_base.resolver import JSONResolver, TextProjectionContext
from app.persistence.info_base.repository import BlockRepository
from app.business.info_base.resolver.label import format_label
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.main import InArcForm, OutArcForm, StarsGraphForm
from app.schemas.info_base.relation import RelationForm

from .schema import GitHubAccount, GitHubList, GitHubRepository


ACCOUNT_RESOLVER_ID = "extensions.github.account.v1"
REPOSITORY_RESOLVER_ID = "extensions.github.repository.v1"
LIST_RESOLVER_ID = "extensions.github.list.v1"


class GitHubGraphIntegrityError(RuntimeError):
  """Exact GitHub graph identity is ambiguous or malformed."""


type GitHubNode = GitHubAccount | GitHubRepository | GitHubList


class GitHubResolver[Node: GitHubNode](JSONResolver[Node], rso_type=None):
  @classmethod
  def create_block(cls, content: Node, storage: int | None = None) -> BlockForm:
    canonical = cls.content_model.model_validate(content)
    return BlockForm(
      resolver=cls.__rsotype__,
      content=canonical.model_dump_json(),
      storage=storage,
    )

  @classmethod
  def create_graph(cls, content: Node) -> StarsGraphForm:
    return StarsGraphForm(block=cls.create_block(content))

  async def get_existing_async(self, blocks: BlockRepository) -> BlockModel | None:
    content = self.decode_json(self._block.content)
    matches = await blocks.find_json_field(self._block.resolver, "node_id", content.node_id)
    if len(matches) > 1:
      raise GitHubGraphIntegrityError(
        f"GitHub node {content.node_id!r} resolves to multiple Blocks"
      )
    return matches[0] if matches else None


class GitHubAccountResolver(
  GitHubResolver[GitHubAccount],
  rso_type=ACCOUNT_RESOLVER_ID,
):
  """Resolve one GitHub user or organization account."""

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context
    account = await self.get_solved_content(
      refresh=refresh,
      materialize_missing=materialize_missing,
    )
    return f"{account.name} (@{account.login})" if account.name else f"@{account.login}"

  async def get_label(self, *, refresh: bool = False) -> str:
    account = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    return format_label(f"github {account.kind}", account.login)


class GitHubRepositoryResolver(
  GitHubResolver[GitHubRepository],
  rso_type=REPOSITORY_RESOLVER_ID,
):
  """Resolve one GitHub Repository."""

  @classmethod
  def create_graph(
    cls,
    content: GitHubRepository,
    owner: GitHubAccount | None = None,
  ) -> StarsGraphForm:
    incoming = (
      (
        InArcForm(
          relation=RelationForm(content="owns"),
          from_graph=GitHubAccountResolver.create_graph(owner),
        ),
      )
      if owner is not None
      else ()
    )
    return StarsGraphForm(block=cls.create_block(content), in_arcs=incoming)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context
    repository = await self.get_solved_content(
      refresh=refresh,
      materialize_missing=materialize_missing,
    )
    parts = [repository.name_with_owner]
    if repository.description:
      parts.append(repository.description)
    if repository.primary_language:
      parts.append(f"Language: {repository.primary_language}")
    if repository.topics:
      parts.append(f"Topics: {', '.join(repository.topics)}")
    return "\n".join(parts)

  async def get_label(self, *, refresh: bool = False) -> str:
    repository = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    return format_label("github repository", repository.name_with_owner)


class GitHubListResolver(
  GitHubResolver[GitHubList],
  rso_type=LIST_RESOLVER_ID,
):
  """Resolve one GitHub List independently of current membership."""

  @classmethod
  def create_graph(
    cls,
    content: GitHubList,
    *,
    owner: GitHubAccount | None = None,
    repositories: typing.Iterable[GitHubRepository] = (),
  ) -> StarsGraphForm:
    incoming = (
      (
        InArcForm(
          relation=RelationForm(content="owns"),
          from_graph=GitHubAccountResolver.create_graph(owner),
        ),
      )
      if owner is not None
      else ()
    )
    outgoing = tuple(
      OutArcForm(
        relation=RelationForm(content="contains"),
        to_graph=GitHubRepositoryResolver.create_graph(repository),
      )
      for repository in repositories
    )
    return StarsGraphForm(
      block=cls.create_block(content),
      in_arcs=incoming,
      out_arcs=outgoing,
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context
    list_ = await self.get_solved_content(
      refresh=refresh,
      materialize_missing=materialize_missing,
    )
    return "\n".join(part for part in (list_.name, list_.description) if part)

  async def get_label(self, *, refresh: bool = False) -> str:
    list_ = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    return format_label("github list", list_.name)


__all__ = [
  "ACCOUNT_RESOLVER_ID",
  "GitHubAccountResolver",
  "GitHubGraphIntegrityError",
  "GitHubListResolver",
  "GitHubRepositoryResolver",
  "LIST_RESOLVER_ID",
  "REPOSITORY_RESOLVER_ID",
]
