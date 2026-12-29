from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
import datetime
from functools import partial
from math import ceil
import os
import socket
from threading import Lock
from typing import Any

from psycopg import Connection, connect, sql
from psycopg.errors import ConnectionTimeout, QueryCanceled
from psycopg.pq import TransactionStatus

from inkcre_core.libs.obsrv.database_traffic import observe_direct_connection

from .connection import database_connection, psycopg_database_url
from .constants import (
  ANONYMOUS_ROLE,
  APPLICATION_TABLES,
  AUTHENTICATED_ROLE,
  AUTHENTICATOR_ROLE,
  CONTRACT_FORMAT,
  CONTRACT_REVISION,
  CORE_RUNTIME_ROLE,
  DEVELOPMENT_PEER_ID,
  DEVELOPMENT_PEER_NAME,
  INTERNAL_SCHEMA,
  PROTOCOL_SCHEMA,
)
from .profile import (
  BUILTIN_JOB_TYPES,
  BUILTIN_STORAGES,
  BUILTIN_STORAGE_TYPES,
)
from .migration import get_repository_heads
from .protocol import PROTOCOL_FUNCTIONS, protocol_database_function_signatures


TABLE_PRIVILEGES = {
  "DELETE",
  "INSERT",
  "MAINTAIN",
  "REFERENCES",
  "SELECT",
  "TRIGGER",
  "TRUNCATE",
  "UPDATE",
}
EXTENSIONS_TABLE_PRIVILEGES = TABLE_PRIVILEGES - {"UPDATE"}
EXTENSIONS_UPDATE_COLUMNS = {"config", "nickname", "state"}
CORE_EXTENSIONS_UPDATE_COLUMNS = {"state"}
SEQUENCE_PRIVILEGES = {"SELECT", "UPDATE", "USAGE"}


@dataclass(frozen=True)
class ContractReadiness:
  """Stable readiness result used by the CLI and HTTP runtime."""

  profile: str
  components: dict[str, dict[str, Any]]

  @property
  def ready(self) -> bool:
    return all(
      component.get("status") in {"ok", "not_required"}
      for component in self.components.values()
    )

  @property
  def reason(self) -> str:
    if self.ready:
      return "ready"
    for name, component in self.components.items():
      if component.get("status") not in {"ok", "not_required"}:
        return f"{name}_mismatch"
    return "database_contract_mismatch"

  def as_dict(self) -> dict[str, Any]:
    return {
      "format": CONTRACT_FORMAT,
      "status": "ok" if self.ready else "error",
      "profile": self.profile,
      "contract": {
        "revision": CONTRACT_REVISION,
      },
      **self.components,
    }


def _queue_role_check(connection: Connection) -> Callable[[], dict[str, Any]]:
  expected = {
    AUTHENTICATED_ROLE: (False, False),
    ANONYMOUS_ROLE: (False, False),
    AUTHENTICATOR_ROLE: (True, False),
    CORE_RUNTIME_ROLE: (True, True),
  }
  roles = connection.execute(
    """
    SELECT
      rolname,
      rolcanlogin,
      rolinherit,
      rolsuper,
      rolcreatedb,
      rolcreaterole,
      rolreplication,
      rolbypassrls
    FROM pg_roles
    WHERE rolname = ANY(%s)
    """,
    (list(expected),),
  )
  parents_by_role = connection.execute(
    """
    SELECT member.rolname, array_agg(parent.rolname ORDER BY parent.rolname)
    FROM pg_auth_members AS membership
    JOIN pg_roles AS parent ON parent.oid = membership.roleid
    JOIN pg_roles AS member ON member.oid = membership.member
    WHERE member.rolname = ANY(%s)
    GROUP BY member.rolname
    """,
    (list(expected),),
  )

  def evaluate() -> dict[str, Any]:
    actual = {row[0]: row[1:] for row in roles.fetchall()}
    problems: list[str] = []
    for role_name, (login, inherit) in expected.items():
      attributes = actual.get(role_name)
      if attributes is None:
        problems.append(f"missing:{role_name}")
        continue
      if attributes != (login, inherit, False, False, False, False, False):
        problems.append(f"attributes:{role_name}")

    memberships = {role: tuple(parents) for role, parents in parents_by_role.fetchall()}
    required_memberships = {
      AUTHENTICATED_ROLE: (),
      ANONYMOUS_ROLE: (),
      AUTHENTICATOR_ROLE: (AUTHENTICATED_ROLE,),
      CORE_RUNTIME_ROLE: (AUTHENTICATED_ROLE,),
    }
    for role_name, parents in required_memberships.items():
      if memberships.get(role_name, ()) != parents:
        problems.append(f"membership:{role_name}")

    return {
      "status": "ok" if not problems else "error",
      "problems": sorted(problems),
    }

  return evaluate


def _acl_rows(cursor) -> dict[tuple[str, str], set[str]]:
  rows: dict[tuple[str, str], set[str]] = {}
  for target, grantee, privilege in cursor.fetchall():
    rows.setdefault((target, grantee), set()).add(privilege)
  return rows


def _query_relation_acl(
  connection: Connection, relation_kind: str, schema: str = PROTOCOL_SCHEMA
):
  return connection.execute(
    """
    SELECT
      class.relname,
      CASE
        WHEN access.grantee = 0 THEN 'PUBLIC'
        ELSE grantee.rolname
      END,
      access.privilege_type
    FROM pg_class AS class
    JOIN pg_namespace AS namespace ON namespace.oid = class.relnamespace
    CROSS JOIN LATERAL aclexplode(
      COALESCE(
        class.relacl,
        acldefault(
          CASE WHEN class.relkind = 'S' THEN 'S'::"char" ELSE 'r'::"char" END,
          class.relowner
        )
      )
    ) AS access
    LEFT JOIN pg_roles AS grantee ON grantee.oid = access.grantee
    WHERE namespace.nspname = %s
      AND class.relkind = %s
    """,
    (schema, relation_kind),
  )


def _query_function_acl(connection: Connection, schema_name: str):
  return connection.execute(
    """
    SELECT
      procedure.proname,
      CASE
        WHEN access.grantee = 0 THEN 'PUBLIC'
        ELSE grantee.rolname
      END,
      access.privilege_type
    FROM pg_proc AS procedure
    JOIN pg_namespace AS namespace ON namespace.oid = procedure.pronamespace
    CROSS JOIN LATERAL aclexplode(
      COALESCE(procedure.proacl, acldefault('f', procedure.proowner))
    ) AS access
    LEFT JOIN pg_roles AS grantee ON grantee.oid = access.grantee
    WHERE namespace.nspname = %s
    """,
    (schema_name,),
  )


def _query_extension_update_columns(connection: Connection, role: str):
  return connection.execute(
    """
    SELECT column_name
    FROM information_schema.column_privileges
    WHERE table_schema = %s
      AND table_name = 'extensions'
      AND grantee = %s
      AND privilege_type = 'UPDATE'
    """,
    (PROTOCOL_SCHEMA, role),
  )


def _query_default_acl(connection: Connection):
  return connection.execute(
    """
    SELECT
      defaults.defaclobjtype::text,
      CASE
        WHEN access.grantee = 0 THEN 'PUBLIC'
        ELSE grantee.rolname
      END,
      access.privilege_type
    FROM pg_default_acl AS defaults
    JOIN pg_roles AS owner ON owner.oid = defaults.defaclrole
    JOIN pg_namespace AS namespace ON namespace.oid = defaults.defaclnamespace
    CROSS JOIN LATERAL aclexplode(defaults.defaclacl) AS access
    LEFT JOIN pg_roles AS grantee ON grantee.oid = access.grantee
    JOIN inkcre_internal.contract_state AS contract
      ON contract.singleton AND contract.owner_role = owner.rolname
    WHERE namespace.nspname = %s
    """,
    (PROTOCOL_SCHEMA,),
  )


def _queue_privilege_check(connection: Connection) -> Callable[[], dict[str, Any]]:
  table_rows = connection.execute(
    """
    SELECT table_name
    FROM information_schema.tables
    WHERE table_schema = %s
      AND table_type = 'BASE TABLE'
    ORDER BY table_name
    """,
    (PROTOCOL_SCHEMA,),
  )
  sequence_rows = connection.execute(
    """
    SELECT class.relname
    FROM pg_class AS class
    JOIN pg_namespace AS namespace ON namespace.oid = class.relnamespace
    WHERE namespace.nspname = %s
      AND class.relkind = 'S'
    ORDER BY class.relname
    """,
    (PROTOCOL_SCHEMA,),
  )
  function_rows = connection.execute(
    """
    SELECT
      procedure.proname,
      procedure.proargnames,
      ARRAY(
        SELECT format_type(argument.type_oid, NULL)
        FROM unnest(procedure.proargtypes::oid[]) WITH ORDINALITY
          AS argument(type_oid, position)
        ORDER BY argument.position
      ),
      format_type(procedure.prorettype, NULL),
      procedure.proretset,
      procedure.provolatile
    FROM pg_proc AS procedure
    JOIN pg_namespace AS namespace ON namespace.oid = procedure.pronamespace
    WHERE namespace.nspname = %s
    ORDER BY procedure.proname
    """,
    (PROTOCOL_SCHEMA,),
  )
  extension_authority = connection.execute(
    """
    SELECT
      procedure.prosecdef,
      procedure.proconfig = ARRAY['search_path=pg_catalog']::text[]
    FROM pg_proc AS procedure
    WHERE procedure.oid =
      to_regprocedure('inkcre_internal.enforce_extension_state_authority()')
    """
  )
  schema_privileges = connection.execute(
    """
    SELECT
      has_schema_privilege(%s, %s, 'USAGE'),
      has_schema_privilege(%s, %s, 'USAGE'),
      has_schema_privilege(%s, %s, 'USAGE'),
      has_schema_privilege(%s, %s, 'USAGE'),
      has_table_privilege(%s, %s, 'SELECT'),
      has_table_privilege(%s, 'public.alembic_version', 'SELECT')
    """,
    (
      AUTHENTICATED_ROLE,
      PROTOCOL_SCHEMA,
      ANONYMOUS_ROLE,
      PROTOCOL_SCHEMA,
      AUTHENTICATOR_ROLE,
      PROTOCOL_SCHEMA,
      AUTHENTICATED_ROLE,
      INTERNAL_SCHEMA,
      AUTHENTICATED_ROLE,
      f"{INTERNAL_SCHEMA}.contract_state",
      AUTHENTICATED_ROLE,
    ),
  )

  table_acl_rows = _query_relation_acl(connection, "r")
  authenticated_columns = _query_extension_update_columns(connection, AUTHENTICATED_ROLE)
  runtime_columns = _query_extension_update_columns(connection, CORE_RUNTIME_ROLE)
  sequence_acl_rows = _query_relation_acl(connection, "S")
  protocol_function_acl_rows = _query_function_acl(connection, PROTOCOL_SCHEMA)
  internal_function_acl_rows = _query_function_acl(connection, INTERNAL_SCHEMA)
  internal_table_acl_rows = _query_relation_acl(connection, "r", INTERNAL_SCHEMA)
  default_acl_rows = _query_default_acl(connection)

  def evaluate() -> dict[str, Any]:
    problems: list[str] = []

    tables = tuple(row[0] for row in table_rows.fetchall())
    if tables != tuple(sorted(APPLICATION_TABLES)):
      problems.append("protocol_tables")

    def check_acl(
      kind: str, grants: dict[tuple[str, str], set[str]], name: str, expected: set[str]
    ) -> None:
      if grants.get((name, AUTHENTICATED_ROLE)) != expected:
        problems.append(f"{kind}_acl:{name}")
      for denied in ("PUBLIC", ANONYMOUS_ROLE, AUTHENTICATOR_ROLE):
        if grants.get((name, denied)):
          problems.append(f"{kind}_acl:{name}:{denied}")

    table_acls = _acl_rows(table_acl_rows)
    for table_name in APPLICATION_TABLES:
      expected_privileges = (
        EXTENSIONS_TABLE_PRIVILEGES if table_name == "extensions" else TABLE_PRIVILEGES
      )
      check_acl("table", table_acls, table_name, expected_privileges)
    if {row[0] for row in authenticated_columns.fetchall()} != EXTENSIONS_UPDATE_COLUMNS:
      problems.append("column_acl:extensions:update")
    if {row[0] for row in runtime_columns.fetchall()} != CORE_EXTENSIONS_UPDATE_COLUMNS:
      problems.append("column_acl:extensions:core_runtime_update")

    sequence_acls = _acl_rows(sequence_acl_rows)
    sequence_names = [row[0] for row in sequence_rows.fetchall()]
    for sequence_name in sequence_names:
      check_acl("sequence", sequence_acls, sequence_name, SEQUENCE_PRIVILEGES)

    protocol_functions = _acl_rows(protocol_function_acl_rows)
    protocol_function_rows = function_rows.fetchall()
    protocol_function_names = [row[0] for row in protocol_function_rows]
    expected_function_signatures = protocol_database_function_signatures()
    actual_function_signatures = {
      function_name: (
        tuple(argument_names or ()),
        tuple(argument_types),
        return_type,
        returns_set,
        volatility,
      )
      for (
        function_name,
        argument_names,
        argument_types,
        return_type,
        returns_set,
        volatility,
      ) in protocol_function_rows
    }
    if protocol_function_names != sorted(PROTOCOL_FUNCTIONS):
      problems.append("protocol_functions")
    elif actual_function_signatures != expected_function_signatures:
      problems.append("protocol_function_signatures")
    for function_name in protocol_function_names:
      check_acl("function", protocol_functions, function_name, {"EXECUTE"})

    if extension_authority.fetchone() != (False, True):
      problems.append("extension_state_authority_signature")

    internal_functions = _acl_rows(internal_function_acl_rows)
    for function_name in ("check_jwt", "update_updated_at_column", "memo_v1_key"):
      check_acl("internal_function", internal_functions, function_name, {"EXECUTE"})

    internal_tables = _acl_rows(internal_table_acl_rows)
    for table, required in (
      ("publication_snapshots", {"SELECT", "INSERT", "DELETE", "TRUNCATE"}),
      ("semantic_index_targets", {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"}),
      ("semantic_segments", {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"}),
      ("media_features", {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"}),
      ("ai_cost_reservations", {"SELECT", "INSERT", "UPDATE"}),
    ):
      if internal_tables.get((table, CORE_RUNTIME_ROLE)) != required:
        problems.append(f"internal_table_acl:{table}:{CORE_RUNTIME_ROLE}")
      for denied in ("PUBLIC", AUTHENTICATED_ROLE, ANONYMOUS_ROLE, AUTHENTICATOR_ROLE):
        if internal_tables.get((table, denied)):
          problems.append(f"internal_table_acl:{table}:{denied}")

    (schema_privilege_row,) = schema_privileges.fetchall()
    (
      authenticated_usage,
      anonymous_usage,
      authenticator_usage,
      internal_usage,
      internal_table_read,
      lineage_table_read,
    ) = schema_privilege_row
    if (
      not authenticated_usage
      or anonymous_usage
      or authenticator_usage
      or not internal_usage
      or not internal_table_read
      or not lineage_table_read
    ):
      problems.append("schema_acl")

    defaults = _acl_rows(default_acl_rows)
    for object_type, required in (
      ("r", TABLE_PRIVILEGES),
      ("S", SEQUENCE_PRIVILEGES),
      ("f", {"EXECUTE"}),
    ):
      check_acl("default", defaults, object_type, required)

    return {
      "status": "ok" if not problems else "error",
      "problems": sorted(set(problems)),
    }

  return evaluate


def _queue_catalog_check(connection: Connection) -> Callable[[], dict[str, Any]]:
  expected_rows = {
    "storage_types": (
      ("description", "config_schema", "writable"),
      {
        kind.id: (kind.description, kind.config_schema, kind.writable)
        for kind in BUILTIN_STORAGE_TYPES
      },
    ),
    "job_types": (
      ("description", "parameters_schema", "default_timeout_seconds"),
      {
        job.id: (job.description, job.parameters_schema, job.default_timeout_seconds)
        for job in BUILTIN_JOB_TYPES
      },
    ),
    "storages": (
      ("type", "nickname", "config"),
      {
        storage.id: (storage.type, storage.nickname, storage.config)
        for storage in BUILTIN_STORAGES
      },
    ),
  }
  results = {
    table: connection.execute(
      sql.SQL("SELECT id, {} FROM {}.{} WHERE id = ANY(%s)").format(
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.Identifier(PROTOCOL_SCHEMA),
        sql.Identifier(table),
      ),
      (list(rows),),
    )
    for table, (columns, rows) in expected_rows.items()
  }

  def evaluate() -> dict[str, Any]:
    problems: list[str] = []
    for table, (_, rows) in expected_rows.items():
      actual = {row[0]: row[1:] for row in results[table].fetchall()}
      label = "storage" if table == "storages" else table
      for identity, expected in rows.items():
        if actual.get(identity) != expected:
          problems.append(f"{label}:{identity}")

    return {
      "status": "ok" if not problems else "error",
      "problems": sorted(problems),
    }

  return evaluate


def _queue_seed_check(connection: Connection, profile: str):
  if profile != "development":
    return None
  return connection.execute(
    sql.SQL(
      "SELECT name, application_version, labels, config, config_schema, capabilities, "
      "lease_expires_at, created_at, updated_at "
      "FROM {}.peers WHERE id = %s"
    ).format(sql.Identifier(PROTOCOL_SCHEMA)),
    (DEVELOPMENT_PEER_ID,),
  )


def _seed_component(cursor) -> dict[str, Any]:
  if cursor is None:
    return {"status": "not_required"}
  row = cursor.fetchone()
  expected = (
    DEVELOPMENT_PEER_NAME,
    None,
    ["development", "canonical-seed"],
    {},
    {},
    [],
    None,
    datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC),
  )
  stable_row = row[:-1] if row is not None else None
  updated_at = row[-1] if row is not None else None
  return {
    "status": "ok" if stable_row == expected and updated_at is not None else "error",
    "problems": (
      [] if stable_row == expected and updated_at is not None else ["development_peer"]
    ),
  }


def check_database_contract(
  profile: str = "runtime",
  database_url: str | None = None,
  *,
  timeout_seconds: float | None = None,
  open_connection: Callable[..., AbstractContextManager[Connection]] | None = None,
) -> ContractReadiness:
  """Validate the complete database contract without mutating it."""
  if profile not in {"runtime", "development"}:
    raise ValueError(f"unsupported readiness profile: {profile}")

  expected_heads = get_repository_heads()
  components: dict[str, dict[str, Any]] = {
    "database": {"status": "error"},
    "migration": {
      "status": "error",
      "current": [],
      "expected": list(expected_heads),
    },
    "roles": {"status": "error", "problems": ["not_checked"]},
    "privileges": {"status": "error", "problems": ["not_checked"]},
    "catalog": {"status": "error", "problems": ["not_checked"]},
    "seed": {"status": "error", "problems": ["not_checked"]},
  }

  try:
    connect_timeout = ceil(timeout_seconds) if timeout_seconds is not None else None
    connect = open_connection or database_connection
    with connect(
      database_url, connect_timeout=connect_timeout, autocommit=True
    ) as connection:
      own_transaction = connection.info.transaction_status == TransactionStatus.IDLE
      # Send the entire read-only transaction before fetching any result.
      with connection.pipeline():
        if own_transaction:
          connection.execute("BEGIN READ ONLY")
        if timeout_seconds is not None:
          connection.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (str(ceil(timeout_seconds * 1000)),),
          )
        migration = connection.execute(
          "SELECT version_num FROM alembic_version ORDER BY version_num"
        )
        contract = connection.execute(
          sql.SQL(
            "SELECT contract_revision, environment FROM {}.contract_state WHERE singleton"
          ).format(sql.Identifier(INTERNAL_SCHEMA))
        )
        roles = _queue_role_check(connection)
        privileges = _queue_privilege_check(connection)
        catalog = _queue_catalog_check(connection)
        seed = _queue_seed_check(connection, profile)
        if own_transaction:
          connection.execute("COMMIT")

      current_heads = tuple(row[0] for row in migration.fetchall())
      components["migration"] = {
        "status": "ok" if current_heads == expected_heads else "error",
        "current": list(current_heads),
        "expected": list(expected_heads),
      }
      contract_state = contract.fetchone()
      if contract_state is None:
        raise RuntimeError("database contract state is missing")
      revision, environment = contract_state
      expected_environment = "development" if profile == "development" else None
      database_ok = revision == CONTRACT_REVISION and (
        expected_environment is None or environment == expected_environment
      )
      components["database"] = {
        "status": "ok" if database_ok else "error",
        "environment": environment,
      }
      components["roles"] = roles()
      components["privileges"] = privileges()
      components["catalog"] = catalog()
      components["seed"] = _seed_component(seed)
  except Exception as error:
    components["database"] = {
      "status": "error",
      "reason": (
        "probe_timeout"
        if timeout_seconds is not None
        and isinstance(error, (ConnectionTimeout, QueryCanceled))
        else "unreachable_or_contract_unavailable"
      ),
    }

  return ContractReadiness(profile=profile, components=components)


class ReadinessProbe:
  """Reuse one connection across serialized HTTP probes."""

  def __init__(self, database_url: str | None = None) -> None:
    self._database_url = database_url
    self._connection: Connection | None = None
    self._transport: socket.socket | None = None
    self._lock = Lock()
    self._running = False
    self._closed = False

  @contextmanager
  def _connect(
    self, database_url: str | None, *, connect_timeout: int, autocommit: bool
  ) -> Generator[Connection, None, None]:
    with self._lock:
      if self._closed:
        raise ConnectionTimeout("readiness probe closed")
      if self._connection is not None and self._connection.closed:
        self._discard_connection()
      connection = self._connection
    reused = connection is not None
    if connection is None:
      connection = connect(
        psycopg_database_url(database_url),
        connect_timeout=connect_timeout,
        autocommit=autocommit,
        prepare_threshold=None,
        keepalives=1,
        keepalives_idle=5,
        keepalives_interval=3,
        keepalives_count=2,
      )
      try:
        with self._lock:
          if self._closed:
            raise ConnectionTimeout("readiness probe closed")
          self._transport = socket.socket(fileno=os.dup(connection.fileno()))
          self._connection = connection
      except BaseException:
        connection.close()
        raise
    try:
      with observe_direct_connection(connection, reuse=reused):
        yield connection
    except Exception as error:
      with self._lock:
        if self._closed:
          raise ConnectionTimeout("readiness probe closed") from error
        if not connection.broken:
          self._discard_connection()
      raise

  def check(self, timeout_seconds: float) -> ContractReadiness:
    with self._lock:
      self._running = True
      previous = self._connection
    check = partial(
      check_database_contract,
      database_url=self._database_url,
      timeout_seconds=timeout_seconds,
      open_connection=self._connect,
    )
    try:
      result = check()
      # An idle connection may have been dropped by PostgreSQL or its proxy.
      if previous is not None and previous is self._connection and previous.broken:
        return check()
      return result
    finally:
      with self._lock:
        self._running = False
        if self._closed:
          self._discard_connection()

  def _discard_connection(self) -> None:
    if self._transport is not None:
      self._transport.close()
      self._transport = None
    if self._connection is not None:
      self._connection.close()
      self._connection = None

  def close(self) -> None:
    with self._lock:
      self._closed = True
      if self._transport is not None:
        # Wake libpq without calling it concurrently or touching a recycled fd.
        with suppress(OSError):
          self._transport.shutdown(socket.SHUT_RDWR)
      if not self._running:
        self._discard_connection()
