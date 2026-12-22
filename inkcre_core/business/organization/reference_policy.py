"""Opt-in selection for newly archived members of a collection."""

from typing import Annotated
from urllib.parse import urlsplit

import pydantic

from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.business.deployment_config import (
  DeploymentConfigManager,
  DeploymentConfigService,
)
from inkcre_core.business.info_base.resolver.references import MaterialReference
from inkcre_core.business.job import JobManager
from inkcre_core.database_contract.jobs import (
  REFERENCE_EXPANSION,
  ReferenceExpansionParameters,
)
from inkcre_core.persistence.source.uow import SourceUnitOfWork

CONFIG_KEY = "core.organization.reference-expansion"
CONFIG_SCHEMA = CONFIG_KEY + ".v1"
LOGGER = DiagnosticLogger(__name__)

Hostname = Annotated[
  str,
  pydantic.StringConstraints(to_lower=True, pattern=r"^[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"),
]


class CollectionRule(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  max_references: int = pydantic.Field(default=10, ge=1, le=30)
  roles: frozenset[str] = frozenset({"recommendation"})
  kinds: frozenset[str] = frozenset({"web", "repository", "post"})
  hosts: frozenset[Hostname] = frozenset()
  summary_model: pydantic.PositiveInt | None = None

  def accepts(self, reference: MaterialReference) -> bool:
    host = urlsplit(reference.url).hostname or ""
    return (
      reference.role in self.roles
      and (reference.kind or "web") in self.kinds
      and (not self.hosts or any(host == h or host.endswith("." + h) for h in self.hosts))
    )


class ReferencePolicy(pydantic.BaseModel):
  """Rules keyed by the archived collection's Block ID."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  collections: dict[pydantic.PositiveInt, CollectionRule]


DeploymentConfigManager.register_schema(CONFIG_SCHEMA, ReferencePolicy, keys=(CONFIG_KEY,))


async def collection_rule(collection: int) -> CollectionRule | None:
  config = await DeploymentConfigService.get(CONFIG_KEY)
  return config.collections.get(collection) if isinstance(config, ReferencePolicy) else None


async def admit_archived_member(
  block: int, collection: int, *, uow: SourceUnitOfWork
) -> None:
  """Queue a configured collection's new member alongside its archive commit."""
  try:
    async with uow.savepoint():
      record = await uow.configuration.get(CONFIG_KEY)
      if (
        record is None
        or record.schema_id != CONFIG_SCHEMA
        or collection not in ReferencePolicy.model_validate(record.value).collections
      ):
        return
      admission = uow.graph.job_admission
      assert admission is not None
      parameters = ReferenceExpansionParameters(
        block=block, action="collect", automatic_collection=collection
      )
      await JobManager.create_in_uow(
        REFERENCE_EXPANSION.id, parameters.model_dump(mode="json"), uow=admission
      )
  except Exception as error:
    LOGGER.warning(
      "Could not queue reference processing for block %s (collection %s): %s",
      block,
      collection,
      type(error).__name__,
    )
