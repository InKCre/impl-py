from itertools import batched

import httpx
from pydantic import AliasPath, BaseModel, Field, StrictBool, StrictInt, ValidationError

from .schema import (
  GitHubAccount,
  GitHubList,
  GitHubListFact,
  GitHubRepository,
  GitHubRepositoryFact,
  GitHubSnapshot,
)


_REPOSITORY_FIELDS = """
  node_id: id
  database_id: databaseId
  name_with_owner: nameWithOwner
  description url homepage_url: homepageUrl
  is_private: isPrivate
  is_archived: isArchived
  primaryLanguage { name }
  repositoryTopics(first: 20) { nodes { topic { name } } }
  owner {
    __typename node_id: id login url avatar_url: avatarUrl
    ... on User { database_id: databaseId name }
    ... on Organization { database_id: databaseId name }
  }
"""

_PAGE_FIELDS = "totalCount pageInfo { hasNextPage endCursor }"
_ITEMS = f"nodes {{ ... on Repository {{ node_id: id }} }} {_PAGE_FIELDS}"

_ACCOUNT_AND_STARS_QUERY = f"""
query GitHubStars($cursor: String) {{
  parent: viewer {{
    node_id: id database_id: databaseId login name url avatar_url: avatarUrl
    page: starredRepositories(first: 50, after: $cursor) {{
      isOverLimit
      nodes {{ {_REPOSITORY_FIELDS} }}
      {_PAGE_FIELDS}
    }}
  }}
}}
"""

_LISTS_QUERY = f"""
query GitHubLists($cursor: String) {{
  parent: viewer {{
    node_id: id
    page: lists(first: 100, after: $cursor) {{
      nodes {{
        node_id: id name description slug is_private: isPrivate
        page: items(first: 100) {{ {_ITEMS} }}
      }}
      {_PAGE_FIELDS}
    }}
  }}
}}
"""

_LIST_ITEMS_QUERY = f"""
query GitHubListItems($id: ID!, $cursor: String) {{
  parent: node(id: $id) {{
    ... on UserList {{
      node_id: id
      page: items(first: 100, after: $cursor) {{ {_ITEMS} }}
    }}
  }}
}}
"""

_REPOSITORY_QUERY = f"""
query GitHubRepository($owner: String!, $name: String!) {{
  repository(owner: $owner, name: $name, followRenames: false) {{
    {_REPOSITORY_FIELDS}
  }}
}}
"""

_REPOSITORIES_QUERY = f"""
query GitHubRepositories($ids: [ID!]!) {{
  nodes(ids: $ids) {{
    ... on Repository {{ {_REPOSITORY_FIELDS} }}
  }}
}}
"""


class GitHubGraphQLError(RuntimeError):
  """GitHub did not provide one complete valid GraphQL observation."""


type _Object = dict[str, object]


class _Page(BaseModel, hide_input_in_errors=True):
  nodes: list[_Object]
  total: StrictInt = Field(alias="totalCount", ge=0)
  truncated: StrictBool | None = Field(default=None, alias="isOverLimit")
  more: StrictBool = Field(validation_alias=AliasPath("pageInfo", "hasNextPage"))
  cursor: str | None = Field(validation_alias=AliasPath("pageInfo", "endCursor"))


def _object(value: object, context: str) -> _Object:
  if not isinstance(value, dict):
    raise GitHubGraphQLError(f"GitHub GraphQL omitted {context}")
  return value


def _id(node: _Object) -> str:
  value = node.get("node_id")
  if not isinstance(value, str) or not value:
    raise GitHubGraphQLError("GitHub GraphQL omitted a node ID")
  return value


def _repository(node: _Object) -> GitHubRepositoryFact:
  fields = node.copy()
  owner = _object(fields.pop("owner", None), "Repository.owner").copy()
  kind = owner.pop("__typename", None)
  if not isinstance(kind, str) or kind not in ("User", "Organization"):
    raise GitHubGraphQLError("GitHub returned an unsupported account kind")
  language = fields.pop("primaryLanguage", None)
  items = _object(fields.pop("repositoryTopics", None), "repositoryTopics").get("nodes")
  if not isinstance(items, list):
    raise GitHubGraphQLError("GitHub GraphQL returned invalid repository topics")
  topics = []
  for item in items:
    match item:
      case {"topic": {"name": str() as topic}}:
        topics.append(topic)
  fields["primary_language"] = language.get("name") if isinstance(language, dict) else None
  fields["topics"] = topics
  return GitHubRepositoryFact(
    repository=GitHubRepository.model_validate(fields),
    owner=GitHubAccount.model_validate({**owner, "kind": kind.lower()}),
  )


class GitHubGraphQLAdapter:
  """Fetch GitHub repository facts and complete Stars/Lists snapshots."""

  def __init__(self, token: str, *, client: httpx.AsyncClient | None = None):
    self._owned_client = client is None
    self._client = client or httpx.AsyncClient(
      base_url="https://api.github.com",
      headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "InKCre-GitHub-Extension",
        "X-GitHub-Api-Version": "2022-11-28",
      },
      timeout=30,
    )

  async def __aenter__(self) -> "GitHubGraphQLAdapter":
    return self

  async def __aexit__(self, *_exc: object) -> None:
    if self._owned_client:
      await self._client.aclose()

  async def _execute(
    self,
    query: str,
    variables: _Object,
    *,
    optional_root: str | None = None,
  ) -> _Object:
    response = await self._client.post(
      "/graphql",
      json={"query": query, "variables": variables},
    )
    response.raise_for_status()
    payload = _object(response.json(), "response")
    errors = payload.get("errors")
    if errors:
      if not isinstance(errors, list):
        raise GitHubGraphQLError("GitHub GraphQL request failed")
      data = payload.get("data")
      if (
        optional_root is not None
        and (data is None or isinstance(data, dict) and data.get(optional_root) is None)
        and all(
          isinstance(error, dict)
          and error.get("type") == "NOT_FOUND"
          and error.get("path") == [optional_root]
          for error in errors
        )
      ):
        return {optional_root: None}
      messages = [
        str(error.get("message", "unknown GraphQL error"))
        for error in errors
        if isinstance(error, dict)
      ]
      raise GitHubGraphQLError("; ".join(messages) or "GitHub GraphQL request failed")
    return _object(payload.get("data"), "data")

  async def fetch_repository(self, owner: str, name: str) -> GitHubRepositoryFact | None:
    data = await self._execute(
      _REPOSITORY_QUERY, {"owner": owner, "name": name}, optional_root="repository"
    )
    repository = data["repository"]
    return None if repository is None else _repository(_object(repository, "repository"))

  async def _connection(
    self,
    query: str,
    first: _Object | None = None,
  ) -> tuple[_Object, dict[str, _Object]]:
    """A partial collection would delete existing graph edges during reconciliation."""
    variables = {} if first is None else {"id": _id(first)}

    async def read(cursor: str | None) -> _Object:
      data = await self._execute(query, {**variables, "cursor": cursor})
      return _object(data.get("parent"), "page owner")

    parent = first if first is not None else await read(None)
    owner = _id(parent)
    total = None
    seen: set[str] = set()
    rows: dict[str, _Object] = {}
    while True:
      try:
        page = _Page.model_validate(parent.get("page"))
      except ValidationError as error:
        raise GitHubGraphQLError("GitHub GraphQL returned an invalid page") from error
      if query == _ACCOUNT_AND_STARS_QUERY and page.truncated is not False:
        raise GitHubGraphQLError("GitHub truncated the Stars snapshot")
      if total is None:
        total = page.total
      if page.total != total or _id(parent) != owner:
        raise GitHubGraphQLError("GitHub collection changed during pagination")
      for node in page.nodes:
        rows[_id(node)] = node
      if not page.more:
        break
      if not page.cursor or page.cursor in seen or not page.nodes:
        raise GitHubGraphQLError("GitHub pagination did not advance")
      seen.add(page.cursor)
      parent = await read(page.cursor)
    if len(rows) != total:
      raise GitHubGraphQLError("GitHub returned an incomplete collection")
    metadata = (first if first is not None else parent).copy()
    del metadata["page"]
    return metadata, rows

  async def fetch_snapshot(self) -> GitHubSnapshot:
    viewer, stars = await self._connection(_ACCOUNT_AND_STARS_QUERY)
    account = GitHubAccount.model_validate({**viewer, "kind": "user"})
    owner, groups = await self._connection(_LISTS_QUERY)
    if _id(owner) != account.node_id:
      raise GitHubGraphQLError("GitHub viewer changed between Stars and Lists")

    lists = []
    for group in groups.values():
      metadata, members = await self._connection(_LIST_ITEMS_QUERY, group)
      lists.append(
        GitHubListFact(
          list=GitHubList.model_validate(metadata), repository_node_ids=tuple(members)
        )
      )

    missing = {key for item in lists for key in item.repository_node_ids} - stars.keys()
    repositories = [_repository(node) for node in stars.values()]
    for requested in batched(sorted(missing), 50):
      data = await self._execute(_REPOSITORIES_QUERY, {"ids": requested})
      nodes = data.get("nodes")
      if not isinstance(nodes, list):
        raise GitHubGraphQLError("GitHub GraphQL returned invalid Repository nodes")
      facts = [_repository(_object(node, "List-only Repository")) for node in nodes]
      if {fact.repository.node_id for fact in facts} != set(requested):
        raise GitHubGraphQLError("GitHub could not resolve every List Repository")
      repositories.extend(facts)
    return GitHubSnapshot(
      account=account,
      repositories=tuple(repositories),
      starred_repository_node_ids=tuple(stars),
      lists=tuple(lists),
    )


__all__ = ["GitHubGraphQLAdapter", "GitHubGraphQLError"]
