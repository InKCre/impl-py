from dataclasses import asdict
import datetime
from hashlib import sha256
import json

from psycopg import Cursor, sql
from psycopg.types.json import Jsonb

from .connection import DatabaseTarget, database_cursor
from .constants import (
  APPLICATION_TABLES,
  CONTRACT_REVISION,
  DATABASE_ENVIRONMENTS,
  DEVELOPMENT_PEER_ID,
  DEVELOPMENT_PEER_NAME,
  INTERNAL_SCHEMA,
  PROTOCOL_SCHEMA,
)
from .profile import BUILTIN_JOB_TYPES, BUILTIN_STORAGES, BUILTIN_STORAGE_TYPES


class BuiltinCatalog:
  """Profile fields are the columns owned by the artifact, in fingerprint order."""

  def __init__(self, table: str, *profiles: dict[str, object]):
    self.table = table
    columns = [key for key in profiles[0] if key != "id"]
    self.rows = {p["id"]: tuple(p[k] for k in columns) for p in profiles}
    # The Peer labels are a PostgreSQL array. Its capabilities are a JSON array.
    self.arguments = [
      {
        k: Jsonb(v) if isinstance(v, dict) or k == "capabilities" else v
        for k, v in row.items()
      }
      for row in profiles
    ]
    name = sql.Identifier(PROTOCOL_SCHEMA, table)
    projection = sql.SQL(", ").join(map(sql.Identifier, ["id", *columns]))
    self.select = sql.SQL("SELECT {} FROM {}").format(projection, name)
    self.by_id = self.select + sql.SQL(" WHERE id = ANY(%s)")
    if table == "peers":
      self.by_id += sql.SQL(" AND updated_at IS NOT NULL")
    self.upsert = sql.SQL(
      "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT (id) DO UPDATE SET {}"
    ).format(
      name,
      projection,
      sql.SQL(", ").join(map(sql.Placeholder, ["id", *columns])),
      sql.SQL(", ").join(
        sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(key)) for key in columns
      ),
    )

  def reconcile(self, cursor: Cursor) -> None:
    cursor.executemany(self.upsert, self.arguments)


BUILTIN_CATALOGS = (
  BuiltinCatalog("storage_types", *map(asdict, BUILTIN_STORAGE_TYPES)),
  BuiltinCatalog("job_types", *map(asdict, BUILTIN_JOB_TYPES)),
  BuiltinCatalog("storages", *map(asdict, BUILTIN_STORAGES)),
)
DEVELOPMENT_PEER = BuiltinCatalog(
  "peers",
  {
    "id": DEVELOPMENT_PEER_ID,
    "name": DEVELOPMENT_PEER_NAME,
    "application_version": None,
    "labels": ["development", "canonical-seed"],
    "config": {},
    "config_schema": {},
    "capabilities": [],
    "lease_expires_at": None,
    "created_at": datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC),
  },
)


def configure_environment(
  environment: str,
  database_url: DatabaseTarget = None,
) -> None:
  """Set an immutable database environment identity after migration."""
  if environment not in DATABASE_ENVIRONMENTS:
    raise ValueError(f"unsupported database environment: {environment}")

  with database_cursor(database_url) as cursor:
    cursor.execute(
      sql.SQL(
        "SELECT environment FROM {}.contract_state WHERE singleton FOR UPDATE"
      ).format(sql.Identifier(INTERNAL_SCHEMA))
    )
    row = cursor.fetchone()
    if row is None:
      raise RuntimeError("database contract state is not initialized")
    current = row[0]
    if current not in {"runtime", environment}:
      raise ValueError(
        f"database environment is immutable: {current} cannot become {environment}"
      )
    cursor.execute(
      sql.SQL(
        "UPDATE {}.contract_state "
        "SET environment = %s, contract_revision = %s, "
        "updated_at = CURRENT_TIMESTAMP "
        "WHERE singleton"
      ).format(sql.Identifier(INTERNAL_SCHEMA)),
      (environment, CONTRACT_REVISION),
    )


def reconcile_builtins(database_url: DatabaseTarget = None) -> None:
  """Upsert artifact-owned catalogs without starting any runtime service."""
  with database_cursor(database_url) as cursor:
    for catalog in BUILTIN_CATALOGS:
      catalog.reconcile(cursor)


def _require_development(cursor) -> None:
  cursor.execute(
    sql.SQL("SELECT environment FROM {}.contract_state WHERE singleton").format(
      sql.Identifier(INTERNAL_SCHEMA)
    )
  )
  row = cursor.fetchone()
  if row is None or row[0] != "development":
    raise ValueError("operation requires a development database identity")


def seed_development(database_url: DatabaseTarget = None) -> None:
  """Restore the same development Peer that the readiness check expects."""
  with database_cursor(database_url) as cursor:
    _require_development(cursor)
    DEVELOPMENT_PEER.reconcile(cursor)


def truncate_development(database_url: DatabaseTarget = None) -> None:
  """Delete application rows only after proving the database is development."""
  with database_cursor(database_url) as cursor:
    _require_development(cursor)
    relations = sql.SQL(", ").join(
      sql.Identifier(PROTOCOL_SCHEMA, table_name) for table_name in APPLICATION_TABLES
    )
    cursor.execute(sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY CASCADE").format(relations))


def development_baseline_fingerprint(
  database_url: DatabaseTarget = None,
) -> str:
  """Return a value-safe fingerprint of deterministic baseline records."""
  with database_cursor(database_url) as cursor:
    _require_development(cursor)
    document: dict[str, object] = {}
    for catalog in BUILTIN_CATALOGS:
      cursor.execute(catalog.select + sql.SQL(" ORDER BY id"))
      document[catalog.table] = cursor.fetchall()
    cursor.execute(
      sql.SQL("SELECT name, nickname FROM {}.extensions ORDER BY name").format(
        sql.Identifier(PROTOCOL_SCHEMA)
      )
    )
    document["extensions"] = cursor.fetchall()
    cursor.execute(
      sql.SQL(
        "SELECT id, description, config_schema, collect_config_schema, "
        "backfill_config_schema FROM {}.sources_types ORDER BY id"
      ).format(sql.Identifier(PROTOCOL_SCHEMA))
    )
    document["source_types"] = cursor.fetchall()
    cursor.execute(
      sql.SQL(
        "SELECT id::text, name, application_version, labels, config, config_schema, "
        "capabilities, EXTRACT(EPOCH FROM lease_expires_at)::bigint, "
        "EXTRACT(EPOCH FROM created_at)::bigint FROM {}.peers WHERE id = %s"
      ).format(sql.Identifier(PROTOCOL_SCHEMA)),
      (DEVELOPMENT_PEER_ID,),
    )
    document["development_peer"] = cursor.fetchall()

  encoded = json.dumps(
    document,
    default=str,
    separators=(",", ":"),
    sort_keys=True,
  ).encode()
  return sha256(encoded).hexdigest()
