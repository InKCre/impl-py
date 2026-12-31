from unittest.mock import AsyncMock

import pytest

from inkcre_core.business.deployment_config import DeploymentConfigService
from app.business.extension.config import (
  ExtensionRegistryDeploymentConfig,
  resolve_extension_registry_origin,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.peer import CorePeerConfig
from app.settings import settings


@pytest.mark.parametrize(
  "value",
  [
    "ftp://registry.test",
    "https://:8042",
    "https://registry.test:abc",
    "https://registry.test:65536",
    "https://user@registry.test",
    "https://registry.test/simple/",
    "https://registry.test?channel=preview",
    "https://registry.test#fragment",
  ],
)
def test_registry_origin_rejects_non_origin_values(value: str):
  for model in (CorePeerConfig, ExtensionRegistryDeploymentConfig):
    with pytest.raises(ValueError, match=r"one HTTP\(S\) origin"):
      model(extension_registry_url=value)


_DEPLOYED = ExtensionRegistryDeploymentConfig.model_validate(
  {"extension_registry_url": "https://deployment.test/"}
)


@pytest.mark.parametrize(
  ("peer", "deployment", "expected", "deployment_reads"),
  [
    ("https://peer.test/", _DEPLOYED, "https://peer.test", 0),
    ("  ", _DEPLOYED, "https://deployment.test", 1),
    (None, None, "https://process.test", 1),
  ],
)
async def test_registry_precedence(
  monkeypatch, peer, deployment, expected, deployment_reads
):
  override = CorePeerConfig(extension_registry_url=peer)
  read = AsyncMock(return_value=deployment)
  monkeypatch.setattr(
    PeerManager, "get_current_config_async", AsyncMock(return_value=override)
  )
  monkeypatch.setattr(DeploymentConfigService, "get", read)
  monkeypatch.setattr(settings, "extension_registry_url", "https://process.test/")

  assert await resolve_extension_registry_origin() == expected
  assert read.await_count == deployment_reads


def test_deployment_registry_rejects_unknown_fields():
  with pytest.raises(ValueError):
    ExtensionRegistryDeploymentConfig.model_validate({"registry_url": "https://typo.test"})
