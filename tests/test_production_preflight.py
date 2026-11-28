import json
import os
from pathlib import Path
import uuid

import psycopg
import pytest

from scripts.automation.production_preflight import (
  checked_in_production_profile,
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

  assert set(quiescence_conflicts(inventory, CORE_PEER_ID)) == {
    "another Peer still has an active database lease",
    "a database Job is still running",
    "database sessions remain after the configured apps were stopped",
  }


@pytest.mark.parametrize(
  "sessions",
  [
    [],
    [{"backend_type": "client backend", "state": "idle", "transaction_started_at": None}],
  ],
  ids=["stopped", "idle-pooler"],
)
def test_quiescence_gate_allows_core_lease_and_pending_jobs(sessions) -> None:
  inventory = {
    "peers": [{"id": str(CORE_PEER_ID), "lease_active": True}],
    "active_jobs": [{"status": "pending"}],
    "database_sessions": sessions,
  }
  assert quiescence_conflicts(inventory, CORE_PEER_ID) == []


@pytest.mark.parametrize(
  "session",
  [
    {
      "backend_type": "client backend",
      "state": "active",
      "transaction_started_at": None,
    },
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


def test_flush_lsn_reports_a_position_observed_on_the_disposable_database() -> None:
  database_url = os.environ.get("INKCRE_TEST_POSTGRES_ADMIN_URL")
  if not database_url:
    pytest.skip("a disposable PostgreSQL URL is not configured")

  class FlushCursor(psycopg.Cursor):
    def fetchone(self):
      with psycopg.Cursor(self.connection) as observer:
        observer.execute("SHOW transaction_read_only")
        assert observer.fetchone() == ("on",)
      return super().fetchone()

  with psycopg.connect(database_url, autocommit=True) as connection:
    before = connection.execute("SELECT pg_current_wal_flush_lsn()").fetchone()
    assert before is not None
    connection.cursor_factory = FlushCursor
    position = read_flush_lsn(connection)
    connection.cursor_factory = psycopg.Cursor
    within_observation = connection.execute(
      "SELECT %s::pg_lsn <= %s::pg_lsn AND %s::pg_lsn <= pg_current_wal_flush_lsn()",
      (before[0], position, position),
    ).fetchone()
    assert within_observation == (True,)


def test_app_configuration_check_redacts_secrets_and_matches_roles_and_branch() -> None:
  owner_url = "postgresql://neondb_owner:owner-secret@ep-prod.neon.tech:5432/neondb"
  core_config = json.dumps(
    {
      "DATABASE_URL": "postgresql+psycopg://inkcre_core:core-secret@ep-prod.neon.tech/neondb",
      "JWT_SECRET": "shared-jwt-secret",
      "PEER_ID": str(CORE_PEER_ID),
    }
  )
  postgrest_config = json.dumps(
    {
      "PGRST_DB_URI": "postgresql://authenticator:postgrest-secret@ep-prod.neon.tech/neondb",
      "PGRST_JWT_SECRET": "shared-jwt-secret",
    }
  )

  report = verify_app_configuration(owner_url, core_config, postgrest_config, CORE_APP_NAME)

  assert report == {
    "core_database_matches_neon_branch": True,
    "postgrest_database_matches_neon_branch": True,
    "core_database_role": "inkcre_core",
    "postgrest_database_role": "authenticator",
    "jwt_secrets_match": True,
    "core_peer_id": str(CORE_PEER_ID),
    "expected_core_peer_id": str(CORE_PEER_ID),
  }


def test_app_configuration_rejects_wrong_database_branch() -> None:
  owner_url = "postgresql://neondb_owner:owner-secret@ep-prod.neon.tech/neondb"
  core_config = json.dumps(
    {
      "DATABASE_URL": "postgresql://inkcre_core:core-secret@ep-other.neon.tech/neondb",
      "JWT_SECRET": "shared-jwt-secret",
      "PEER_ID": str(CORE_PEER_ID),
    }
  )
  postgrest_config = json.dumps(
    {
      "PGRST_DB_URI": "postgresql://authenticator:postgrest-secret@ep-prod.neon.tech/neondb",
      "PGRST_JWT_SECRET": "shared-jwt-secret",
    }
  )

  with pytest.raises(ValueError, match="selected deployment identity"):
    verify_app_configuration(owner_url, core_config, postgrest_config, CORE_APP_NAME)


def test_app_configuration_rejects_peer_id_outside_canonical_app_identity() -> None:
  owner_url = "postgresql://neondb_owner:owner-secret@ep-prod.neon.tech/neondb"
  core_config = json.dumps(
    {
      "DATABASE_URL": "postgresql://inkcre_core:core-secret@ep-prod.neon.tech/neondb",
      "JWT_SECRET": "shared-jwt-secret",
      "PEER_ID": str(uuid.uuid4()),
    }
  )
  postgrest_config = json.dumps(
    {
      "PGRST_DB_URI": "postgresql://authenticator:postgrest-secret@ep-prod.neon.tech/neondb",
      "PGRST_JWT_SECRET": "shared-jwt-secret",
    }
  )

  with pytest.raises(ValueError, match="selected deployment identity"):
    verify_app_configuration(owner_url, core_config, postgrest_config, CORE_APP_NAME)


def test_checked_in_production_profile_is_reported_as_declared_source_data() -> None:
  profile = checked_in_production_profile(
    Path("deploy/profiles/production.json").read_text(encoding="utf-8")
  )

  assert profile["environment"] == "production"
  assert uuid.UUID(profile["core_peer_id"])
  assert profile["contract_revision"]
  assert profile["migration_head"]
