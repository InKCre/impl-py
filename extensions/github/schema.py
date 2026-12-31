from __future__ import annotations

import typing

import pydantic


class GitHubAccount(pydantic.BaseModel, extra="forbid"):
  """One canonical GitHub user or organization account."""

  node_id: str
  database_id: int | None = None
  kind: typing.Literal["user", "organization"]
  login: str
  name: str | None = None
  url: str
  avatar_url: str | None = None


class GitHubRepository(pydantic.BaseModel, extra="forbid"):
  """Stable Repository identity and useful source-authored metadata."""

  node_id: str
  database_id: int | None = None
  name_with_owner: str
  description: str | None = None
  url: str
  homepage_url: str | None = None
  primary_language: str | None = None
  topics: tuple[str, ...] = ()
  is_private: bool
  is_archived: bool


class GitHubList(pydantic.BaseModel, extra="forbid"):
  """One GitHub List independent of its current membership."""

  node_id: str
  name: str
  description: str | None = None
  slug: str
  is_private: bool


class GitHubRepositoryFact(pydantic.BaseModel, extra="forbid"):
  """One Repository together with its current canonical owner."""

  repository: GitHubRepository
  owner: GitHubAccount


class GitHubListFact(pydantic.BaseModel, extra="forbid"):
  """One List and the exact Repository identities visible in its snapshot."""

  list: GitHubList
  repository_node_ids: tuple[str, ...] = ()


class GitHubSnapshot(pydantic.BaseModel, extra="forbid"):
  """One complete authenticated Stars and Lists observation."""

  account: GitHubAccount
  repositories: tuple[GitHubRepositoryFact, ...] = ()
  starred_repository_node_ids: tuple[str, ...] = ()
  lists: tuple[GitHubListFact, ...] = ()


class GitHubSourceConfig(pydantic.BaseModel, extra="forbid"):
  """Credentials for one GitHub access context."""

  github_token: str = pydantic.Field(
    min_length=1, title="GitHub token", json_schema_extra={"format": "password"}
  )


class GitHubSourceState(pydantic.BaseModel, extra="forbid"):
  """Stable external account binding accepted by one Source."""

  account_node_id: str | None = None


__all__ = [
  "GitHubAccount",
  "GitHubList",
  "GitHubListFact",
  "GitHubRepository",
  "GitHubRepositoryFact",
  "GitHubSnapshot",
  "GitHubSourceConfig",
  "GitHubSourceState",
]
