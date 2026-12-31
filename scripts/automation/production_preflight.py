import datetime
import json
import os
import sys
import uuid
from typing import LiteralString
from urllib.parse import unquote, urlsplit

from psycopg import Connection
from psycopg.rows import DictRow, dict_row

from app.database_contract.connection import database_connection
from inkcre_core.database_contract.constants import (
  ANONYMOUS_ROLE,
  AUTHENTICATED_ROLE,
  AUTHENTICATOR_ROLE,
  CORE_RUNTIME_ROLE,
  CONTRACT_REVISION,
  INTERNAL_SCHEMA,
  PROTOCOL_SCHEMA,
)
from app.database_contract.migration import (
  get_repository_heads,
  get_repository_revisions,
  is_linear_upgrade,
)


def _database_identity(value: str) -> tuple[str, int | None, str, str]:
  parsed = urlsplit(value)
  if parsed.scheme not in {"postgresql", "postgresql+psycopg"}:
    raise ValueError("database URL scheme is not PostgreSQL")
  if not parsed.hostname or not parsed.path.strip("/") or not parsed.username:
    raise ValueError("database URL identity is incomplete")
  return (
    parsed.hostname.lower(),
    parsed.port or 5432,
    unquote(parsed.path.strip("/")),
    unquote(parsed.username),
  )


def verify_app_configuration(
  owner_database_url: str,
  core_config_json: str,
  postgrest_config_json: str,
  core_app_name: str,
) -> dict:
  """Compare configured database identities without returning secret values."""
  core = json.loads(core_config_json)
  postgrest = json.loads(postgrest_config_json)
  for config, required in (
    (core, ("DATABASE_URL", "JWT_SECRET", "PEER_ID")),
    (postgrest, ("PGRST_DB_URI", "PGRST_JWT_SECRET")),
  ):
    if any(not isinstance(config.get(key), str) or not config[key] for key in required):
      raise ValueError("required production configuration is missing")

  owner = _database_identity(owner_database_url)
  core_identity = _database_identity(core["DATABASE_URL"])
  postgrest_identity = _database_identity(postgrest["PGRST_DB_URI"])
  core_matches = core_identity[:3] == owner[:3] and core_identity[3] == CORE_RUNTIME_ROLE
  postgrest_matches = (
    postgrest_identity[:3] == owner[:3] and postgrest_identity[3] == AUTHENTICATOR_ROLE
  )
  jwt_matches = core["JWT_SECRET"] == postgrest["PGRST_JWT_SECRET"]
  peer_id = str(uuid.UUID(core["PEER_ID"]))
  expected_peer_id = str(uuid.uuid5(uuid.NAMESPACE_URL, core_app_name))
  if (
    not core_matches
    or not postgrest_matches
    or not jwt_matches
    or peer_id != expected_peer_id
  ):
    raise ValueError(
      "production app configuration does not match the selected deployment identity"
    )
  return {
    "core_database_matches_neon_branch": core_matches,
    "postgrest_database_matches_neon_branch": postgrest_matches,
    "core_database_role": core_identity[3],
    "postgrest_database_role": postgrest_identity[3],
    "jwt_secrets_match": jwt_matches,
    "core_peer_id": peer_id,
    "expected_core_peer_id": expected_peer_id,
  }


def collect_database_inventory(connection: Connection, core_peer_id: uuid.UUID) -> dict:
  """Take one transactionally consistent, read-only operational snapshot."""
  with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")

    def query(statement: LiteralString, params: tuple = ()) -> list[DictRow]:
      return [
        {
          key: value.isoformat() if isinstance(value, datetime.date) else value
          for key, value in row.items()
        }
        for row in cursor.execute(statement, params)
      ]

    migrations = query("SELECT version_num FROM alembic_version ORDER BY version_num")
    contract = query(f"""
      SELECT contract_revision, environment, owner_role
      FROM {INTERNAL_SCHEMA}.contract_state
      WHERE singleton
    """)
    if len(contract) != 1:
      raise RuntimeError("database contract state is missing or ambiguous")
    current = contract[0]

    peers = query(f"""
      SELECT id::text, name, application_version, lease_expires_at,
             COALESCE(lease_expires_at > transaction_timestamp(), false) AS lease_active
      FROM {PROTOCOL_SCHEMA}.peers
      ORDER BY id
    """)
    if not any(row["id"] == str(core_peer_id) for row in peers):
      raise RuntimeError("configured Core Peer ID is not registered in the database")

    schema = query(
      """
      SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = %s AND table_name = 'extensions'
          AND column_name = 'installations'
      ) AS installations, to_regclass(%s) IS NOT NULL AS participations
      """,
      (PROTOCOL_SCHEMA, f"{PROTOCOL_SCHEMA}.extension_peer_participations"),
    )[0]
    if schema["installations"]:
      selection_source = "extension_installations"
      selections = query(f"""
        SELECT extension.name, installation.peer_id,
               installation.data ->> 'distribution' AS distribution,
               installation.data ->> 'version' AS version,
               (installation.data ->> 'enabled')::boolean AS enabled,
               installation.data ->> 'source_repository' AS source_repository
        FROM {PROTOCOL_SCHEMA}.extensions AS extension
        CROSS JOIN LATERAL
          jsonb_each(extension.installations) AS installation(peer_id, data)
        ORDER BY installation.peer_id, extension.name
      """)
    elif schema["participations"]:
      selection_source = "peer_participations"
      selections = query(f"""
        SELECT name, peer_id::text, distribution, version, enabled,
               to_jsonb(participation) ->> 'source_repository' AS source_repository
        FROM {PROTOCOL_SCHEMA}.extension_peer_participations AS participation
        ORDER BY peer_id, name
      """)
    else:
      selection_source = "legacy_extension_snapshot"
      selections = query(f"""
        SELECT extension.name, peer_id::text, NULL::text AS distribution,
               extension.version, true AS enabled, NULL::text AS source_repository
        FROM {PROTOCOL_SCHEMA}.extensions AS extension
        CROSS JOIN LATERAL unnest(extension.enabled) AS peer_id
        ORDER BY peer_id, extension.name
      """)

    active_jobs = query(f"""
      SELECT id, type, status::text, created_at, started_at, abort_requested
      FROM {PROTOCOL_SCHEMA}.jobs
      WHERE status IN ('pending', 'running')
      ORDER BY id
    """)
    role_names = [
      ANONYMOUS_ROLE,
      AUTHENTICATED_ROLE,
      AUTHENTICATOR_ROLE,
      CORE_RUNTIME_ROLE,
      current["owner_role"],
    ]
    roles = query(
      """
      SELECT rolname AS name, rolcanlogin AS can_login, rolinherit AS inherits,
             rolsuper AS superuser, rolcreatedb AS create_database,
             rolcreaterole AS create_role, rolreplication AS replication,
             rolbypassrls AS bypass_rls
      FROM pg_roles
      WHERE rolname = ANY(%s)
      ORDER BY rolname
      """,
      (role_names,),
    )
    role_memberships = query(
      """
      SELECT member.rolname AS member, granted.rolname AS granted_role,
             membership.admin_option
      FROM pg_auth_members AS membership
      JOIN pg_roles AS member ON member.oid = membership.member
      JOIN pg_roles AS granted ON granted.oid = membership.roleid
      WHERE member.rolname = ANY(%s) OR granted.rolname = ANY(%s)
      ORDER BY member.rolname, granted.rolname
      """,
      (role_names, role_names),
    )
    table_privileges = query(
      """
      SELECT role.rolname AS role, table_.relname AS "table",
             has_schema_privilege(role.oid, namespace.oid, 'USAGE') AS schema_usage,
             has_table_privilege(role.oid, table_.oid, 'SELECT') AS "select",
             has_table_privilege(role.oid, table_.oid, 'INSERT') AS "insert",
             has_table_privilege(role.oid, table_.oid, 'UPDATE') AS "update",
             has_table_privilege(role.oid, table_.oid, 'DELETE') AS "delete"
      FROM pg_roles AS role
      CROSS JOIN pg_namespace AS namespace
      JOIN pg_class AS table_ ON table_.relnamespace = namespace.oid
      WHERE role.rolname = ANY(%s)
        AND namespace.nspname = %s
        AND table_.relkind IN ('r', 'p')
        AND table_.relname = ANY(%s)
      ORDER BY role.rolname, table_.relname
      """,
      (
        role_names,
        PROTOCOL_SCHEMA,
        ["peers", "extensions", "extension_peer_participations", "jobs"],
      ),
    )
    sessions = query("""
      SELECT usename AS "user", application_name AS application, backend_type,
             state, xact_start AS transaction_started_at
      FROM pg_stat_activity
      WHERE datname = current_database() AND pid <> pg_backend_pid()
      ORDER BY usename, application_name, backend_type
    """)

    return {
      "snapshot_at": datetime.datetime.now(datetime.UTC).isoformat(),
      "current_migration_heads": [row["version_num"] for row in migrations],
      "candidate_migration_heads": list(get_repository_heads()),
      "database_contract": {
        "current_revision": current["contract_revision"],
        "candidate_revision": CONTRACT_REVISION,
        "environment": current["environment"],
        "owner_role": current["owner_role"],
      },
      "core_peer_id": str(core_peer_id),
      "peers": peers,
      "extension_selection_source": selection_source,
      "extension_selections": selections,
      "active_jobs": active_jobs,
      "roles": roles,
      "role_memberships": role_memberships,
      "table_privileges": table_privileges,
      "database_sessions": sessions,
      "observation_limit": (
        "This is one read-only database snapshot. It does not prove that every external "
        "Peer or direct database writer has stopped."
      ),
    }


def writer_conflicts(inventory: dict, core_peer_id: uuid.UUID) -> list[str]:
  conflicts = []
  external_peers = [
    peer
    for peer in inventory["peers"]
    if peer["id"] != str(core_peer_id) and peer["lease_active"]
  ]
  if external_peers:
    conflicts.append("another Peer still has an active database lease")
  if any(job["status"] == "running" for job in inventory["active_jobs"]):
    conflicts.append("a database Job is still running")
  return conflicts


def demo_route(inventory: dict, *, manual: bool = False) -> str:
  """Classify the actual database before comparing it to the new image's ACLs."""
  current = inventory["current_migration_heads"]
  target = inventory["candidate_migration_heads"]
  contract = inventory["database_contract"]
  if contract["environment"] != "production":
    raise ValueError("refusing a non-production database")
  if len(current) != 1 or len(target) != 1:
    raise ValueError("expected exactly one installed and one candidate migration head")
  if manual:
    # The operator can apply both parents of a recorded merge. Only an exact
    # ancestor of this artifact's sole head is a valid starting point.
    if (
      tuple(target) != get_repository_heads()
      or current[0] not in get_repository_revisions()
    ):
      raise ValueError("maintenance requires a known revision and the artifact's sole head")
  elif current == target:
    return "regular"
  elif not is_linear_upgrade(current[0], target[0]):
    raise ValueError(
      "no single forward path; check the read-only inventory before manual maintenance"
    )
  conflicts = writer_conflicts(inventory, uuid.UUID(inventory["core_peer_id"]))
  if conflicts:
    raise ValueError(", ".join(conflicts))
  return "maintenance"


def quiescence_conflicts(inventory: dict, core_peer_id: uuid.UUID) -> list[str]:
  """Return observed work that blocks a maintenance migration after app shutdown."""
  conflicts = writer_conflicts(inventory, core_peer_id)
  idle_sessions = all(
    session.get("backend_type") == "client backend"
    and session.get("state") == "idle"
    and session.get("transaction_started_at") is None
    for session in inventory["database_sessions"]
  )
  if not idle_sessions:
    conflicts.append("database sessions remain after the configured apps were stopped")
  return conflicts


def read_flush_lsn(connection) -> str:
  """Return the current WAL flush position for a stopped, quiescent database."""
  with connection.transaction():
    cursor = connection.cursor()
    cursor.execute("SET TRANSACTION READ ONLY")
    cursor.execute("SELECT pg_current_wal_flush_lsn()::text")
    row = cursor.fetchone()
  if not row or not isinstance(row[0], str) or "/" not in row[0]:
    raise RuntimeError("PostgreSQL returned an invalid WAL flush LSN")
  return row[0]


def main() -> int:
  if sys.argv[1:] == ["flush-lsn"]:
    database_url = os.environ.get("MIGRATION_DATABASE_URL")
    if not database_url:
      print("MIGRATION_DATABASE_URL is required", file=sys.stderr)
      return 2
    try:
      with database_connection(database_url) as connection:
        print(read_flush_lsn(connection))
    except Exception:
      print("Could not read the PostgreSQL WAL flush LSN", file=sys.stderr)
      return 1
    return 0

  database_url = os.environ.get("MIGRATION_DATABASE_URL")
  app_database_identity_url = os.environ.get("APP_DATABASE_IDENTITY_URL")
  core_app_name = os.environ.get("HEROKU_APP_NAME")
  core_config_json = os.environ.get("CORE_CONFIG_JSON")
  postgrest_config_json = os.environ.get("POSTGREST_CONFIG_JSON")
  if not (
    database_url
    and app_database_identity_url
    and core_app_name
    and core_config_json
    and postgrest_config_json
  ):
    print("Production inventory inputs are incomplete", file=sys.stderr)
    return 2
  try:
    app_configuration = verify_app_configuration(
      app_database_identity_url,
      core_config_json,
      postgrest_config_json,
      core_app_name,
    )
    core_peer_id = uuid.UUID(app_configuration["core_peer_id"])
    with database_connection(database_url) as connection:
      inventory = collect_database_inventory(connection, core_peer_id)
  except Exception:
    print(
      "Production database inventory failed; no mutation was attempted.",
      file=sys.stderr,
    )
    return 1

  report = {
    "source_revision": os.environ.get("HEAD_SHA", "unknown"),
    "image_digest": os.environ.get("CORE_IMAGE_DIGEST", "unknown"),
    "application_configuration": app_configuration,
    "inventory": inventory,
  }
  if os.environ.get("PLAN_DEMO_DELIVERY") == "true":
    try:
      report["route"] = demo_route(
        inventory, manual=os.environ.get("MANUAL_MAINTENANCE") == "true"
      )
    except ValueError as error:
      print(f"Demo deployment blocked before shutdown: {error}", file=sys.stderr)
      return 1
  rendered = json.dumps(report, indent=2, sort_keys=True)
  print(rendered)
  summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
  if summary_path:
    with open(summary_path, "a", encoding="utf-8") as summary:
      summary.write("### Core production read-only inventory\n\n```json\n")
      summary.write(rendered)
      summary.write("\n```\n")
  if os.environ.get("REQUIRE_QUIESCENT_DATABASE") == "true":
    conflicts = quiescence_conflicts(inventory, core_peer_id)
    planned = os.environ.get("PLANNED_REVISION")
    if planned and inventory["current_migration_heads"] != [planned]:
      conflicts.append("the migration revision changed during shutdown")
    if conflicts:
      print(
        "Database is not quiescent for migration: " + "; ".join(conflicts),
        file=sys.stderr,
      )
      return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
