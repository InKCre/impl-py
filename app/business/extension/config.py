import pydantic

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.peer.main import normalize_registry_origin
from app.settings import settings


EXTENSION_REGISTRY_CONFIG_KEY = "extension.registry"
EXTENSION_REGISTRY_CONFIG_SCHEMA = "extension.registry.config.v1"


class ExtensionRegistryDeploymentConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  """Deployment default overridden only by an executing Host Peer."""

  extension_registry_url: str | None = None

  @pydantic.field_validator("extension_registry_url")
  @classmethod
  def validate_registry_origin(cls, value: str | None) -> str | None:
    if value is None or not value.strip():
      return None
    return normalize_registry_origin(value)


_CONFIG = DeploymentConfig(
  EXTENSION_REGISTRY_CONFIG_KEY,
  EXTENSION_REGISTRY_CONFIG_SCHEMA,
  ExtensionRegistryDeploymentConfig,
)


async def resolve_extension_registry_origin() -> str:
  """Resolve one immutable origin snapshot for a Host operation."""
  peer_override = (await PeerManager.get_current_config_async()).extension_registry_url
  if peer_override is not None:
    return peer_override
  deployment = await _CONFIG.get()
  if deployment is not None and deployment.extension_registry_url is not None:
    return deployment.extension_registry_url
  return normalize_registry_origin(settings.extension_registry_url)
