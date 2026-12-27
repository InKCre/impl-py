import json
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import os
import time
import uuid
from unittest.mock import MagicMock, call

import psycopg
import pytest

from scripts.automation import production_preflight
from scripts.automation.production_preflight import (
  quiescence_conflicts,
  read_flush_lsn,
  verify_app_configuration,
)


CORE_APP_NAME = "inkcre-core-production"
CORE_PEER_ID = uuid.uuid5(uuid.NAMESPACE_URL, CORE_APP_NAME)


def test_quiescence_gate_rejects_observed_peers_jobs_and_sessions() -> None:
  inventory = {
    "peers": [
      {"id": str(CORE_PEER_ID), "lease_active": True},
      {"id": str(uuid.uuid4()), "lease_active": True},
    ],
    "active_jobs": [{"status": "running"}],
    "database_sessions": [{"user": "authenticator"}],
  }

  assert quiescence_conflicts(inventory, CORE_PEER_ID) == [
    "another Peer still has an active database lease",
    "a database Job is still running",
    "database sessions remain after the configured apps were stopped",
  ]


def test_quiescence_gate_allows_only_core_lease_and_pending_jobs() -> None:
  inventory = {
    "peers": [{"id": str(CORE_PEER_ID), "lease_active": True}],
    "active_jobs": [{"status": "pending"}],
    "database_sessions": [],
  }

  assert quiescence_conflicts(inventory, CORE_PEER_ID) == []


@pytest.mark.parametrize(
  "session",
  [
    {
      "backend_type": "client backend",
      "state": "idle in transaction (aborted)",
      "transaction_started_at": "2026-10-14T05:00:00Z",
    },
    {
      "backend_type": "client backend",
      "state": "idle",
      "transaction_started_at": "2026-10-14T05:00:00Z",
    },
    {
      "backend_type": "background worker",
      "state": "idle",
      "transaction_started_at": None,
    },
    {"state": "disabled"},
  ],
)
def test_quiescence_gate_rejects_non_idle_or_unknown_database_sessions(
  session: dict,
) -> None:
  inventory = {
    "peers": [{"id": str(CORE_PEER_ID), "lease_active": True}],
    "active_jobs": [],
    "database_sessions": [session],
  }

  assert quiescence_conflicts(inventory, CORE_PEER_ID) == [
    "database sessions remain after the configured apps were stopped",
  ]


@pytest.mark.database
def test_quiescence_gate_tracks_real_postgresql_session_states() -> None:
  from app.database_contract.connection import psycopg_database_url

  database_url = psycopg_database_url(os.environ["MIGRATION_DATABASE_URL"])

  inventory = {
    "peers": [{"id": str(CORE_PEER_ID), "lease_active": True}],
    "active_jobs": [],
    "database_sessions": [],
  }
  with (
    psycopg.connect(database_url, autocommit=True) as subject,
    psycopg.connect(database_url, autocommit=True) as observer,
  ):
    subject_pid = subject.info.backend_pid

    def observe_subject() -> dict:
      row = observer.execute(
        """
        SELECT backend_type, state, xact_start
        FROM pg_stat_activity
        WHERE pid = %s
        """,
        (subject_pid,),
      ).fetchone()
      assert row is not None
      return {
        "backend_type": row[0],
        "state": row[1],
        "transaction_started_at": row[2],
      }

    inventory["database_sessions"] = [observe_subject()]
    assert quiescence_conflicts(inventory, CORE_PEER_ID) == []

    subject.execute("BEGIN")
    inventory["database_sessions"] = [observe_subject()]
    assert inventory["database_sessions"][0]["state"] == "idle in transaction"
    assert inventory["database_sessions"][0]["transaction_started_at"] is not None
    assert quiescence_conflicts(inventory, CORE_PEER_ID) == [
      "database sessions remain after the configured apps were stopped",
    ]
    subject.execute("ROLLBACK")

    lock_key = uuid.uuid4().int >> 65
    observer.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
    with ThreadPoolExecutor(max_workers=1) as executor:
      query = executor.submit(
        subject.execute, "SELECT pg_advisory_xact_lock(%s)", (lock_key,)
      )
      try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
          session = observe_subject()
          if session["state"] == "active":
            inventory["database_sessions"] = [session]
            assert quiescence_conflicts(inventory, CORE_PEER_ID) == [
              "database sessions remain after the configured apps were stopped",
            ]
            break
          time.sleep(0.02)
        else:
          pytest.fail("could not observe the disposable PostgreSQL query as active")
      finally:
        observer.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
      query.result(timeout=5)

    inventory["database_sessions"] = [observe_subject()]
    assert inventory["database_sessions"][0]["state"] == "idle"
    assert inventory["database_sessions"][0]["transaction_started_at"] is None
    assert quiescence_conflicts(inventory, CORE_PEER_ID) == []


def test_flush_lsn_is_read_only_and_validates_the_database_value() -> None:
  connection = MagicMock(spec=psycopg.Connection)
  cursor = connection.cursor.return_value
  cursor.fetchone.side_effect = [("0/AB12CD34",), ("not-an-lsn",)]

  assert read_flush_lsn(connection) == "0/AB12CD34"
  connection.transaction.assert_called_once_with()
  assert cursor.execute.call_args_list == [
    call("SET TRANSACTION READ ONLY"),
    call("SELECT pg_current_wal_flush_lsn()::text"),
  ]
  with pytest.raises(RuntimeError, match="invalid WAL flush LSN"):
    read_flush_lsn(connection)


OWNER_URL = "postgresql://neondb_owner:owner-secret@ep-prod.neon.tech:5432/neondb"
POSTGREST_CONFIG = json.dumps(
  {
    "PGRST_DB_URI": "postgresql://authenticator:postgrest-secret@ep-prod.neon.tech/neondb",
    "PGRST_JWT_SECRET": "shared-jwt-secret",
  }
)


def _core_config(
  host: str = "ep-prod", peer: uuid.UUID = CORE_PEER_ID, *, driver: str = ""
) -> str:
  return json.dumps(
    {
      "DATABASE_URL": f"postgresql{driver}://inkcre_core:core-secret@{host}.neon.tech/neondb",
      "JWT_SECRET": "shared-jwt-secret",
      "PEER_ID": str(peer),
    }
  )


def test_app_configuration_check_redacts_secrets_and_matches_roles_and_branch() -> None:
  report = verify_app_configuration(
    OWNER_URL, _core_config(driver="+psycopg"), POSTGREST_CONFIG, CORE_APP_NAME
  )

  assert report == {
    "core_database_matches_neon_branch": True,
    "postgrest_database_matches_neon_branch": True,
    "core_database_role": "inkcre_core",
    "postgrest_database_role": "authenticator",
    "jwt_secrets_match": True,
    "core_peer_id": str(CORE_PEER_ID),
    "expected_core_peer_id": str(CORE_PEER_ID),
  }
  rendered = json.dumps(report)
  assert "owner-secret" not in rendered
  assert "core-secret" not in rendered
  assert "postgrest-secret" not in rendered
  assert "shared-jwt-secret" not in rendered


@pytest.mark.parametrize(
  "core",
  [_core_config(host="ep-other"), _core_config(peer=uuid.UUID(int=1))],
  ids=["wrong-database-branch", "wrong-peer-id"],
)
def test_app_configuration_rejects_wrong_deployment_identity(core: str) -> None:
  with pytest.raises(ValueError, match="selected deployment identity"):
    verify_app_configuration(OWNER_URL, core, POSTGREST_CONFIG, CORE_APP_NAME)


def test_inventory_command_uses_heroku_peer_identity_without_checked_in_profile(
  monkeypatch, capsys, tmp_path
) -> None:
  database_url = "postgresql://owner:secret@ep-prod.neon.tech/neondb"
  summary_path = tmp_path / "summary.md"
  for name, value in {
    "MIGRATION_DATABASE_URL": database_url,
    "APP_DATABASE_IDENTITY_URL": database_url,
    "HEROKU_APP_NAME": CORE_APP_NAME,
    "CORE_CONFIG_JSON": _core_config(),
    "POSTGREST_CONFIG_JSON": POSTGREST_CONFIG,
    "HEAD_SHA": "source-revision",
    "CORE_IMAGE_DIGEST": "image-digest",
    "GITHUB_STEP_SUMMARY": str(summary_path),
  }.items():
    monkeypatch.setenv(name, value)
  monkeypatch.delenv("PRODUCTION_PROFILE_JSON", raising=False)
  monkeypatch.delenv("CORE_PEER_ID", raising=False)
  monkeypatch.delenv("REQUIRE_QUIESCENT_DATABASE", raising=False)
  monkeypatch.setattr(production_preflight.sys, "argv", ["production_preflight"])

  inventory = {
    "current_migration_heads": ["old-head"],
    "candidate_migration_heads": ["new-head"],
    "database_contract": {
      "current_revision": "old-contract",
      "candidate_revision": "new-contract",
    },
  }

  connection = object()
  database = MagicMock(return_value=nullcontext(connection))
  collect = MagicMock(return_value=inventory)
  monkeypatch.setattr(production_preflight, "database_connection", database)
  monkeypatch.setattr(production_preflight, "collect_database_inventory", collect)
  assert production_preflight.main() == 0
  database.assert_called_once_with(database_url)
  collect.assert_called_once_with(connection, CORE_PEER_ID)
  captured = capsys.readouterr()
  assert captured.err == ""
  report = json.loads(captured.out)
  assert report["application_configuration"]["core_peer_id"] == str(CORE_PEER_ID)
  assert report["inventory"] == inventory
  assert "checked_in_production_profile" not in report
  assert captured.out in summary_path.read_text(encoding="utf-8")
