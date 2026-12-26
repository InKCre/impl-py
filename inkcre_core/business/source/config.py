import pydantic

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.schemas.info_base.storage import StorageID
from inkcre_core.schemas.source import SourceModel
from inkcre_core.persistence.source.uow import SourceUnitOfWork


SOURCE_CONFIG_KEY = "core.source"
SOURCE_CONFIG_SCHEMA_ID = "core.source.config.v1"
POSTGRESQL_BINARY_STORAGE_ID = -4


class SourceDeploymentConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  default_storage: StorageID = POSTGRESQL_BINARY_STORAGE_ID


_CONFIG = DeploymentConfig(
  SOURCE_CONFIG_KEY, SOURCE_CONFIG_SCHEMA_ID, SourceDeploymentConfig
)


async def resolve_writable_storage_async(
  source: SourceModel, uow: SourceUnitOfWork
) -> WritableStorage:
  """Resolve storage using the caller's Source/graph/config transaction."""
  storage_id = source.storage
  if storage_id is None:
    record = await uow.configuration.get(_CONFIG.key)
    config = _CONFIG.restore(record) or SourceDeploymentConfig()
    storage_id = config.default_storage
  return await StorageManager.resolve_write_target(storage_id, uow.graph.storage)
