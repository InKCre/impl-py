from __future__ import annotations

import typing

from app.business.info_base.resolver import DocumentResolver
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


class GitHubResolver[Node: GitHubNode](DocumentResolver[Node, str], rso_type=None):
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

  def text_from(self, account: GitHubAccount) -> str:
    return f"{account.name} (@{account.login})" if account.name else f"@{account.login}"

  def label_from(self, account: GitHubAccount) -> str:
    return format_label(f"github {account.kind}", account.login)


def _ownership(owner: GitHubAccount | None) -> tuple[InArcForm, ...]:
  if owner is None:
    return ()
  return (
    InArcForm(
      relation=RelationForm(content="owns"),
      from_graph=GitHubAccountResolver.create_graph(owner),
    ),
  )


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
    return StarsGraphForm(block=cls.create_block(content), in_arcs=_ownership(owner))

  def text_from(self, repository: GitHubRepository) -> str:
    parts = [repository.name_with_owner]
    if repository.description:
      parts.append(repository.description)
    if repository.primary_language:
      parts.append(f"Language: {repository.primary_language}")
    if repository.topics:
      parts.append(f"Topics: {', '.join(repository.topics)}")
    return "\n".join(parts)

  def label_from(self, repository: GitHubRepository) -> str:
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
    outgoing = tuple(
      OutArcForm(
        relation=RelationForm(content="contains"),
        to_graph=GitHubRepositoryResolver.create_graph(repository),
      )
      for repository in repositories
    )
    return StarsGraphForm(
      block=cls.create_block(content),
      in_arcs=_ownership(owner),
      out_arcs=outgoing,
    )

  def text_from(self, list_: GitHubList) -> str:
    return "\n".join(part for part in (list_.name, list_.description) if part)

  def label_from(self, list_: GitHubList) -> str:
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
