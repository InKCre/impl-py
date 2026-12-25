from functools import partial
import os

from fastapi.testclient import TestClient
import pytest

from app.database_contract.connection import database_connection
from app.health import check_database_readiness
from app.runtime import RuntimePhase, RuntimeStatus


@pytest.mark.database
def test_readyz_detects_committed_database_contract_drift(monkeypatch):
  import run

  owner_url = os.environ["MIGRATION_DATABASE_URL"]
  monkeypatch.setattr(
    run,
    "check_database_readiness",
    partial(check_database_readiness, os.environ["INKCRE_TEST_DATABASE_URL"]),
  )
  monkeypatch.setattr(run, "RUNTIME_STATUS", RuntimeStatus(RuntimePhase.READY, "ready"))
  monkeypatch.setattr(run.api_app.state, "database_readiness", None, raising=False)

  client = TestClient(run.api_app)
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
