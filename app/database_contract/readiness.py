from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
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

from .catalog import BUILTIN_CATALOGS, DEVELOPMENT_PEER_CREATED, DEVELOPMENT_PEER_LABELS
from .roles import INTERNAL_FUNCTIONS, ROLES, query_roles, read_roles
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
    return self.reason == "ready"

  @property
  def reason(self) -> str:
    for name, component in self.components.items():
      if component.get("status") not in {"ok", "not_required"}:
        return f"{name}_mismatch"
    return "ready"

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


def _component(problems: list[str]) -> dict[str, object]:
  return {"status": "error" if problems else "ok", "problems": sorted(set(problems))}


def _queue_role_check(connection: Connection) -> Callable[[], dict[str, Any]]:
  pending = query_roles(connection)

  def evaluate() -> dict[str, Any]:
    actual = read_roles(pending)
    problems = []
    for name, expected in ROLES.items():
      role = actual.get(name)
      if role is None:
        problems.append(f"missing:{name}")
      elif role.attributes != expected.attributes:
        problems.append(f"attributes:{name}")
      if (role.parents if role else ()) != expected.parents:
        problems.append(f"membership:{name}")
    return _component(problems)

  return evaluate


def _queue_privilege_check(connection: Connection) -> Callable[[], dict[str, Any]]:
  # Each object contributes an ACL, even a sequence with every grant revoked.
  # Preserve the difference between a NULL ACL (server defaults) and an empty ACL.
  access = connection.execute(
    """
    WITH objects(kind, target, acl) AS (
      SELECT CASE WHEN n.nspname = %(internal)s THEN 'internal_table'
                  WHEN c.relkind = 'S' THEN 'sequence' ELSE 'table' END,
             c.relname::text, COALESCE(c.relacl, acldefault(c.relkind, c.relowner))
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE (n.nspname = %(protocol)s AND c.relkind IN ('r', 'S'))
         OR (n.nspname = %(internal)s AND c.relkind = 'r')
      UNION ALL
      SELECT CASE WHEN n.nspname = %(internal)s THEN 'internal_function'
                  ELSE 'function' END,
             p.proname::text, COALESCE(p.proacl, acldefault('f', p.proowner))
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname IN (%(protocol)s, %(internal)s)
      UNION ALL
      SELECT 'default', d.defaclobjtype::text, d.defaclacl
      FROM pg_default_acl d
      JOIN pg_roles owner ON owner.oid = d.defaclrole
      JOIN pg_namespace n ON n.oid = d.defaclnamespace
      JOIN inkcre_internal.contract_state contract
        ON contract.singleton AND contract.owner_role = owner.rolname
      WHERE n.nspname = %(protocol)s
    )
    SELECT kind, target, CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE g.rolname END,
           array_agg(a.privilege_type)
    FROM objects
    LEFT JOIN LATERAL aclexplode(acl) a ON true
    LEFT JOIN pg_roles g ON g.oid = a.grantee
    GROUP BY 1, 2, 3
    """,
    {"protocol": PROTOCOL_SCHEMA, "internal": INTERNAL_SCHEMA},
  )
  columns = connection.execute(
    """
    SELECT grantee, array_agg(column_name::text)
    FROM information_schema.column_privileges
    WHERE table_schema = %s AND table_name = 'extensions'
      AND privilege_type = 'UPDATE' AND grantee IN (%s, %s)
    GROUP BY grantee
    """,
    (PROTOCOL_SCHEMA, AUTHENTICATED_ROLE, CORE_RUNTIME_ROLE),
  )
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
    SELECT has_schema_privilege(%(auth)s, %(protocol)s, 'USAGE')
       AND NOT has_schema_privilege(%(anonymous)s, %(protocol)s, 'USAGE')
       AND NOT has_schema_privilege(%(authenticator)s, %(protocol)s, 'USAGE')
       AND has_schema_privilege(%(auth)s, %(internal)s, 'USAGE')
       AND has_table_privilege(%(auth)s, %(contract)s, 'SELECT')
       AND has_table_privilege(%(auth)s, 'public.alembic_version', 'SELECT')
    """,
    {
      "auth": AUTHENTICATED_ROLE,
      "anonymous": ANONYMOUS_ROLE,
      "authenticator": AUTHENTICATOR_ROLE,
      "protocol": PROTOCOL_SCHEMA,
      "internal": INTERNAL_SCHEMA,
      "contract": f"{INTERNAL_SCHEMA}.contract_state",
    },
  )

  def evaluate() -> dict[str, Any]:
    problems: list[str] = []
    grants = {
      (kind, name, role): set(rights) for kind, name, role, rights in access.fetchall()
    }

    def check(kind: str, name: str, expected: set[str]) -> None:
      if grants.get((kind, name, AUTHENTICATED_ROLE)) != expected:
        problems.append(f"{kind}_acl:{name}")
      for denied in ("PUBLIC", ANONYMOUS_ROLE, AUTHENTICATOR_ROLE):
        if grants.get((kind, name, denied)):
          problems.append(f"{kind}_acl:{name}:{denied}")

    if [row[0] for row in table_rows.fetchall()] != sorted(APPLICATION_TABLES):
      problems.append("protocol_tables")
    for table in APPLICATION_TABLES:
      check(
        "table",
        table,
        EXTENSIONS_TABLE_PRIVILEGES if table == "extensions" else TABLE_PRIVILEGES,
      )
    allowed = {role: set(names) for role, names in columns.fetchall()}
    if allowed.get(AUTHENTICATED_ROLE) != EXTENSIONS_UPDATE_COLUMNS:
      problems.append("column_acl:extensions:update")
    if allowed.get(CORE_RUNTIME_ROLE) != CORE_EXTENSIONS_UPDATE_COLUMNS:
      problems.append("column_acl:extensions:core_runtime_update")
    for sequence in {name for kind, name, _ in grants if kind == "sequence"}:
      check("sequence", sequence, SEQUENCE_PRIVILEGES)

    functions = function_rows.fetchall()
    names = [row[0] for row in functions]
    signatures = {
      name: (tuple(args or ()), tuple(types), returns, many, volatility)
      for name, args, types, returns, many, volatility in functions
    }
    if names != sorted(PROTOCOL_FUNCTIONS):
      problems.append("protocol_functions")
    elif signatures != protocol_database_function_signatures():
      problems.append("protocol_function_signatures")
    for name in names:
      check("function", name, {"EXECUTE"})
    if extension_authority.fetchone() != (False, True):
      problems.append("extension_state_authority_signature")
    for signature in INTERNAL_FUNCTIONS:
      check("internal_function", signature.partition("(")[0], {"EXECUTE"})

    history = "publication_snapshots"
    if grants.get(("internal_table", history, CORE_RUNTIME_ROLE)) != {
      "SELECT",
      "INSERT",
      "DELETE",
      "TRUNCATE",
    }:
      problems.append(f"internal_table_acl:{history}:{CORE_RUNTIME_ROLE}")
    for denied in ("PUBLIC", AUTHENTICATED_ROLE, ANONYMOUS_ROLE, AUTHENTICATOR_ROLE):
      if grants.get(("internal_table", history, denied)):
        problems.append(f"internal_table_acl:{history}:{denied}")

    if schema_privileges.fetchone() != (True,):
      problems.append("schema_acl")
    check("default", "r", TABLE_PRIVILEGES)
    check("default", "S", SEQUENCE_PRIVILEGES)
    check("default", "f", {"EXECUTE"})
    return _component(problems)

  return evaluate


def _queue_catalog_check(connection: Connection) -> Callable[[], dict[str, Any]]:
  results = [
    (
      catalog,
      connection.execute(
        catalog.select + sql.SQL(" WHERE id = ANY(%s)"), (list(catalog.rows),)
      ),
    )
    for catalog in BUILTIN_CATALOGS
  ]

  def evaluate() -> dict[str, Any]:
    problems = []
    for catalog, cursor in results:
      actual = {row[0]: row[1:] for row in cursor.fetchall()}
      label = "storage" if catalog.table == "storages" else catalog.table
      problems.extend(
        f"{label}:{identity}"
        for identity, row in catalog.rows.items()
        if actual.get(identity) != row
      )
    return _component(problems)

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
    DEVELOPMENT_PEER_LABELS,
    {},
    {},
    [],
    None,
    DEVELOPMENT_PEER_CREATED,
  )
  valid = row is not None and row[:-1] == expected and row[-1] is not None
  return _component([] if valid else ["development_peer"])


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
    **{
      name: _component(["not_checked"])
      for name in ("roles", "privileges", "catalog", "seed")
    },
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
