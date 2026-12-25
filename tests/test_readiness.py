import asyncio
from contextlib import nullcontext
import os

from fastapi.testclient import TestClient
import httpx
import pytest

from app.database_contract.connection import database_connection
from app.health import ReadinessProbe
from app.runtime import RuntimePhase, RuntimeStatus


@pytest.fixture
def readyz_app(monkeypatch):
  import run

  checker = ReadinessProbe(os.environ["INKCRE_TEST_DATABASE_URL"])
  monkeypatch.setattr(run.api_app.state, "database_readiness_probe", checker, raising=False)
  monkeypatch.setattr(run, "RUNTIME_STATUS", RuntimeStatus(RuntimePhase.READY, "ready"))
  monkeypatch.setattr(run.api_app.state, "database_readiness", None, raising=False)
  monkeypatch.setattr(run.api_app.state, "database_probe", None, raising=False)
  yield run.api_app
  checker.close()


@pytest.mark.database
def test_readyz_detects_committed_database_contract_drift(readyz_app):
  owner_url = os.environ["MIGRATION_DATABASE_URL"]
  client = TestClient(readyz_app)
  assert client.get("/readyz").status_code == 200

  with database_connection(owner_url) as owner:
    owner.execute("REVOKE INSERT ON inkcre_internal.publication_snapshots FROM inkcre_core")
    owner.commit()
    try:
      response = client.get("/readyz")
      assert response.status_code == 503
      assert response.json()["database"]["privileges"]["problems"] == [
        "internal_table_acl:publication_snapshots:inkcre_core"
      ]
    finally:
      owner.execute("GRANT INSERT ON inkcre_internal.publication_snapshots TO inkcre_core")
      owner.commit()

    assert client.get("/readyz").status_code == 200
    original = owner.execute(
      "SELECT nickname FROM inkcre.storages WHERE id = -4"
    ).fetchone()
    assert original is not None
    owner.execute("UPDATE inkcre.storages SET nickname = '*drift*' WHERE id = -4")
    owner.commit()
    try:
      response = client.get("/readyz")
      assert response.status_code == 503
      assert response.json()["database"]["catalog"]["problems"] == ["storage:-4"]
    finally:
      owner.execute(
        "UPDATE inkcre.storages SET nickname = %s WHERE id = -4",
        original,
      )
      owner.commit()

  assert client.get("/readyz").status_code == 200


@pytest.mark.database
def test_readyz_detects_missing_builtin_storage(readyz_app, monkeypatch):
  client = TestClient(readyz_app)
  assert client.get("/readyz").status_code == 200

  with (
    database_connection(os.environ["INKCRE_TEST_DATABASE_URL"]) as connection,
    connection.transaction(force_rollback=True),
    monkeypatch.context() as patch,
  ):
    deletion = connection.execute("DELETE FROM inkcre.storages WHERE id = -4")
    assert deletion.rowcount == 1
    # Use the same transaction so the deletion and any FK effects can be rolled back.
    patch.setattr(
      readyz_app.state.database_readiness_probe,
      "_connect",
      lambda *args, **kw: nullcontext(connection),
    )
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["database"]["catalog"]["problems"] == ["storage:-4"]

  assert client.get("/readyz").status_code == 200


@pytest.mark.database
def test_readyz_returns_503_while_catalog_is_locked(readyz_app, monkeypatch, async_runner):
  from app.settings import settings

  async def scenario():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=readyz_app), base_url="http://test"
    ) as client:
      assert (await client.get("/readyz")).status_code == 200

      with (
        database_connection(os.environ["MIGRATION_DATABASE_URL"]) as owner,
        monkeypatch.context() as patch,
      ):
        owner.execute("LOCK TABLE inkcre.storages IN ACCESS EXCLUSIVE MODE")
        patch.setattr(settings, "readyz_timeout_seconds", 0.25)
        response = await asyncio.wait_for(client.get("/readyz"), timeout=2)
        assert response.status_code == 503
        assert response.json()["database"]["reason"] == "probe_timeout"
        assert response.json()["runtime"]["phase"] == "ready"
        result = await asyncio.wait_for(
          asyncio.shield(readyz_app.state.database_probe), timeout=2
        )
        assert result.components["database"]["reason"] == "probe_timeout"

      assert (await client.get("/readyz")).status_code == 200

  async_runner.run(scenario())


@pytest.mark.database
def test_readyz_reuses_connection_and_recovers_after_disconnect(readyz_app):
  client = TestClient(readyz_app)
  checker = readyz_app.state.database_readiness_probe
  assert client.get("/readyz").status_code == 200
  connection = checker._connection
  assert connection is not None
  assert client.get("/readyz").status_code == 200
  assert checker._connection is connection

  with database_connection(os.environ["MIGRATION_DATABASE_URL"]) as owner:
    terminated = owner.execute(
      "SELECT pg_terminate_backend(%s, 1000)", (connection.info.backend_pid,)
    ).fetchone()
    assert terminated == (True,)
  assert client.get("/readyz").status_code == 200
  assert checker._connection is not connection
