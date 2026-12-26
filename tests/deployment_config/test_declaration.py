from typing import assert_type

import pydantic
import pytest

from inkcre_core.business.deployment_config import (
  DeploymentConfig,
  DeploymentConfigManager,
  UnknownDeploymentConfigSchemaError,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel


def test_optional_setting_still_decodes_the_stored_schema(monkeypatch):
  monkeypatch.setattr(DeploymentConfigManager, "_contracts", {})

  class Config(pydantic.BaseModel):
    port: int

  class Other(pydantic.BaseModel):
    port: int

  setting = DeploymentConfig("test", "test.v2", Config, ignore_mismatch=True)
  DeploymentConfigManager.register_schema("test.v1", Config)
  DeploymentConfigManager.register_schema("other", Other)
  row = DeploymentConfigModel(key=setting.key, schema_id="test.v1", value={"port": "8"})
  restored = assert_type(setting.restore(row), Config | None)
  assert restored == Config(port=8)
  row.schema_id = "other"
  assert setting.restore(row) is None
  row.value = {}
  with pytest.raises(pydantic.ValidationError):
    setting.restore(row)
  row.schema_id = "unknown"
  with pytest.raises(UnknownDeploymentConfigSchemaError):
    setting.restore(row)
