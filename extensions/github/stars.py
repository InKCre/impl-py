from __future__ import annotations

import re

import pydantic

from app.business.source import SourceBase
from app.persistence.source.uow import source_uow
from app.schemas.job import JobModel
from inkcre_core.business.source.linked import ReferenceSource
from inkcre_core.persistence.info_base.uow import graph_uow

from .adapter import GitHubGraphQLAdapter
from .reconcile import GitHubGraphReconciler
from .resolver import REPOSITORY_RESOLVER_ID
from .schema import GitHubSourceConfig


_REPOSITORY_URL = re.compile(
  r"https?://github[.]com/([a-z0-9]+(?:-[a-z0-9]+)*)/([a-z0-9_.-]+)/?"
  r"(?:\?[^#\s]*)?(?:#[^\s]*)?",
  re.ASCII | re.IGNORECASE,
)


def _repository_slug(url: str) -> tuple[str, str] | None:
  match = _REPOSITORY_URL.fullmatch(url)
  if match is None:
    return None
  owner, name = match.groups()
  if name in {".", ".."} or name.lower().endswith(".git"):
    return None
  return owner, name


class Source(
  SourceBase[GitHubSourceConfig], ReferenceSource, config_cls=GitHubSourceConfig
):
  """Synchronize the authenticated GitHub Account's Stars and Lists."""

  @classmethod
  def accepts_reference(cls, url: str) -> bool:
    return _repository_slug(url) is not None

  @classmethod
  async def find_reference(cls, url: str) -> int | None:
    slug = _repository_slug(url)
    if slug is None:
      raise ValueError("Expected a GitHub repository homepage")
    name_with_owner = "/".join(slug)
    async with graph_uow() as uow:
      matches = await uow.blocks.find_json_field_many(
        (REPOSITORY_RESOLVER_ID,),
        "name_with_owner",
        (name_with_owner,),
        case_sensitive=False,
      )
    if len(matches) > 1:
      raise ValueError(f"Multiple GitHub repository Blocks match {name_with_owner}")
    return matches[0].id if matches else None

  async def fetch_reference(self, url: str) -> int:
    slug = _repository_slug(url)
    if slug is None:
      raise ValueError("Expected a GitHub repository homepage")
    source_config = await self.get_config()
    async with GitHubGraphQLAdapter(source_config.github_token) as adapter:
      fact = await adapter.fetch_repository(*slug)
    if fact is None:
      raise ValueError(f"GitHub repository {'/'.join(slug)} is unavailable")
    async with source_uow() as uow:
      return await GitHubGraphReconciler(uow).persist_repository(fact.repository)

  async def collect(self, job: JobModel, config: pydantic.BaseModel) -> None:
    del config
    source_config = await self.get_config()
    async with GitHubGraphQLAdapter(source_config.github_token) as adapter:
      snapshot = await adapter.fetch_snapshot()

    async with source_uow() as uow:
      report = await GitHubGraphReconciler(uow).reconcile(self._id, snapshot)
    job.state = report.model_dump(mode="json")


__all__ = ["Source"]
