from unittest.mock import AsyncMock

import pytest

from inkcre_core.business.deployment_config import DeploymentConfigService
from app.business.extension.config import (
  ExtensionRegistryDeploymentConfig,
  normalize_registry_origin,
  resolve_extension_registry_origin,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.peer import CorePeerConfig
from app.settings import settings


@pytest.mark.parametrize(
  "value",
  [
    "ftp://registry.test",
    "https://user@registry.test",
    "https://registry.test/simple/",
    "https://registry.test?channel=preview",
    "https://registry.test#fragment",
  ],
)
def test_registry_origin_rejects_non_origin_values(value: str):
  with pytest.raises(ValueError, match="one HTTP\\(S\\) origin"):
    normalize_registry_origin(value)


@pytest.mark.parametrize(
  ("deployment_origin", "expected"),
  [
    ("https://deployment.registry.test/", "https://deployment.registry.test"),
    (None, "https://process.registry.test"),
  ],
)
def test_registry_origin_without_peer_override(
  deployment_origin, expected, monkeypatch, async_runner
):
  monkeypatch.setattr(
    PeerManager, "get_current_config_async", AsyncMock(return_value=CorePeerConfig())
  )
  configured = (
    ExtensionRegistryDeploymentConfig(extension_registry_url=deployment_origin)
    if deployment_origin is not None
    else None
  )

  async def get(key):
    assert key == "extension.registry"
    return configured

  monkeypatch.setattr(DeploymentConfigService, "get", get)
  monkeypatch.setattr(
    settings, "extension_registry_url", " https://process.registry.test/ "
  )
  assert async_runner.run(resolve_extension_registry_origin()) == expected


def test_deployment_registry_contract_is_strict():
  with pytest.raises(ValueError, match="Extra inputs are not permitted"):
    ExtensionRegistryDeploymentConfig.model_validate(
      {
        "extension_registry_url": "https://registry.test",
        "unexpected": True,
      }
    )
