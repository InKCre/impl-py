"""Config persistence and timestamp ownership across HTTP, service and direct SQL writes."""

import pydantic
import pytest
from sqlalchemy import text

from app.routes.deployment_config import ROUTER
from inkcre_core.business.deployment_config import (
  DeploymentConfigManager,
  DeploymentConfigService,
)
from inkcre_core.business.graph_retrieval.decision import (
  RETRIEVAL_CONFIG_KEY,
  RETRIEVAL_CONFIG_SCHEMA,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from tests.asgi import router_client
from tests.database import (
  TEST_ENGINE,
  TestSession,
  delete_blocks,
  isolated_config,
  read_block,
  read_relations,
  required_id,
  seed_blocks,
  seed_relation,
)


pytestmark = pytest.mark.database


class ProbeConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  name: str
  enabled: bool = True


SCHEMA_ID = "tests.deployment_config.probe.v1"
DeploymentConfigManager.register_schema(SCHEMA_ID, ProbeConfig)


@pytest.fixture
async def client():
  async with router_client(ROUTER) as http:
    yield http


async def test_config_resource_replace_patch_read_and_explicit_failures(client):
  key = "tests.i0.resource"
  url = f"/configs/{key}"
  unknown, invalid = f"{key}.unknown", f"{key}.invalid"
  with isolated_config(key, unknown, invalid, f"{key}.unknown-write", f"{key}.missing"):
    created = await client.put(url, json={"schema": SCHEMA_ID, "value": {"name": "first"}})
    assert created.status_code == 201
    assert created.json()["schema"] == SCHEMA_ID
    assert "value" not in created.json()
    assert (await client.get(url)).json() == {
      **created.json(),
      "value": {"name": "first", "enabled": True},
    }

    patched = await client.patch(url, json={"name": "second"})
    assert patched.status_code == 200
    assert "value" not in patched.json()
    assert (await client.get(url)).json()["value"] == {"name": "second", "enabled": True}
    assert patched.json() in (await client.get("/configs")).json()["configs"]
    assert patched.json()["schema"] == SCHEMA_ID

    assert (await client.patch(f"{url}.missing", json={})).status_code == 404
    rejected = await client.put(
      f"{url}.unknown-write", json={"schema": "tests.unknown.v1", "value": {}}
    )
    assert rejected.status_code == 422
    assert (await client.delete(url)).status_code == 204
    assert (await client.get(url)).status_code == 404

    # A missing or outdated extension must not hide stored configuration.
    with TestSession.begin() as db:
      db.add(DeploymentConfigModel(key=unknown, schema_id="tests.unknown.v1", value={}))
      db.add(
        DeploymentConfigModel(key=invalid, schema_id=SCHEMA_ID, value={"enabled": True})
      )
    assert (await client.get(f"/configs/{unknown}")).status_code == 200
    assert (await client.get(f"/configs/{invalid}")).status_code == 200


async def test_database_owned_timestamps_ignore_no_op_and_observe_row_changes():
  key = "tests.i0.timestamps"
  first, second = seed_blocks(("first", "second"))
  source, target = required_id(first.id), required_id(second.id)

  def timestamps():
    block = read_block(source)
    assert block is not None
    (edge,) = read_relations(source)
    return block.updated_at, edge.updated_at

  try:
    relation = seed_relation(source, target, "related")
    params = {"key": key, "block": source, "edge": required_id(relation.id)}
    with isolated_config(key):
      config = await DeploymentConfigService.replace(key, SCHEMA_ID, {"name": "first"})
      with TEST_ENGINE.begin() as db:
        db.execute(text("UPDATE inkcre.configs SET value = value WHERE key = :key"), params)
        db.execute(
          text("UPDATE inkcre.blocks SET resolver = resolver WHERE id = :block"), params
        )
        db.execute(
          text("UPDATE inkcre.relations SET content = content WHERE id = :edge"), params
        )
      current = await DeploymentConfigService.read(key)
      assert current is not None and current.updated_at == config.updated_at
      assert timestamps() == (first.updated_at, relation.updated_at)

      patched = await DeploymentConfigService.patch(key, {"name": "second"})
      with TEST_ENGINE.begin() as db:
        db.execute(
          text("UPDATE inkcre.blocks SET resolver = 'core.html.v1' WHERE id = :block"),
          params,
        )
        db.execute(
          text("UPDATE inkcre.relations SET content = 'changed' WHERE id = :edge"), params
        )
      block_time, relation_time = timestamps()
      assert patched.updated_at > config.updated_at
      assert block_time > first.updated_at
      assert relation_time > relation.updated_at
  finally:
    delete_blocks([source, target])


async def test_retrieval_decision_model_config(client):
  url = f"/configs/{RETRIEVAL_CONFIG_KEY}"
  with isolated_config(RETRIEVAL_CONFIG_KEY):
    response = await client.put(url, json={"schema": RETRIEVAL_CONFIG_SCHEMA, "value": {}})
    assert response.status_code == 201
    assert (await client.get(url)).json()["value"] == {"decision_model": ""}
    for invalid in (None, 15, "-15", "other", "9223372036854775808"):
      assert (await client.patch(url, json={"decision_model": invalid})).status_code == 422
    updated = await client.patch(url, json={"decision_model": "15"})
    assert updated.status_code == 200
    assert (await client.get(url)).json()["value"] == {"decision_model": "15"}
