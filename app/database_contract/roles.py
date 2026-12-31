from dataclasses import dataclass
import os
from typing import LiteralString

from psycopg import Connection, Cursor, sql

from .connection import DatabaseTarget, database_cursor
from .constants import (
  ANONYMOUS_ROLE,
  AUTHENTICATED_ROLE,
  AUTHENTICATOR_ROLE,
  CORE_RUNTIME_ROLE,
  INTERNAL_SCHEMA,
  PROTOCOL_SCHEMA,
)


MINIMUM_DATABASE_PASSWORD_BYTES = 32


@dataclass(frozen=True)
class RoleSecrets:
  """Runtime-only passwords used to reconcile login principals."""

  authenticator_password: str
  core_runtime_password: str

  @classmethod
  def from_environment(cls) -> "RoleSecrets":
    authenticator = os.getenv("POSTGREST_DATABASE_PASSWORD", "")
    core_runtime = os.getenv("CORE_DATABASE_PASSWORD", "")
    values = {
      "POSTGREST_DATABASE_PASSWORD": authenticator,
      "CORE_DATABASE_PASSWORD": core_runtime,
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
      raise ValueError(f"missing runtime database secret: {', '.join(missing)}")
    for name, value in values.items():
      if len(value.encode()) < MINIMUM_DATABASE_PASSWORD_BYTES:
        raise ValueError(f"{name} must be at least 32 bytes")
    return cls(
      authenticator_password=authenticator,
      core_runtime_password=core_runtime,
    )


@dataclass(frozen=True)
class Role:
  login: bool = False
  inherit: bool = False
  parents: tuple[str, ...] = ()
  elevated: bool = False

  @property
  def attributes(self) -> tuple[bool, bool, bool]:
    return self.login, self.inherit, self.elevated


ROLES = {
  AUTHENTICATED_ROLE: Role(),
  ANONYMOUS_ROLE: Role(),
  AUTHENTICATOR_ROLE: Role(login=True, parents=(AUTHENTICATED_ROLE,)),
  CORE_RUNTIME_ROLE: Role(login=True, inherit=True, parents=(AUTHENTICATED_ROLE,)),
}


def query_roles(connection: Connection) -> Cursor:
  return connection.execute(
    """
    SELECT rolname, rolcanlogin, rolinherit,
      ARRAY(
        SELECT parent.rolname FROM pg_auth_members m
        JOIN pg_roles parent ON parent.oid = m.roleid
        WHERE m.member = principal.oid ORDER BY parent.rolname
      ),
      rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
    FROM pg_roles AS principal
    WHERE rolname = ANY(%s)
    """,
    (list(ROLES),),
  )


def read_roles(cursor: Cursor) -> dict[str, Role]:
  return {
    name: Role(login, inherit, tuple(parents), elevated)
    for name, login, inherit, parents, elevated in cursor.fetchall()
  }


def _reconcile_roles(cursor: Cursor, secrets: RoleSecrets) -> None:
  passwords = {
    AUTHENTICATOR_ROLE: secrets.authenticator_password,
    CORE_RUNTIME_ROLE: secrets.core_runtime_password,
  }
  current = read_roles(query_roles(cursor.connection))
  # Re-grant after applying the membership inheritance policy.
  for name, role in current.items():
    for parent in role.parents:
      cursor.execute(
        sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(parent), sql.Identifier(name))
      )

  for name, expected in ROLES.items():
    old = current.get(name)
    principal = sql.Identifier(name)
    password = passwords.get(name)
    if old and old.attributes == expected.attributes:
      if password is not None:
        cursor.execute(
          sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(principal, sql.Literal(password))
        )
      continue
    statement = sql.SQL(
      "{} ROLE {} WITH {} {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
    ).format(
      sql.SQL("ALTER" if old else "CREATE"),
      principal,
      sql.SQL("LOGIN" if expected.login else "NOLOGIN"),
      sql.SQL("INHERIT" if expected.inherit else "NOINHERIT"),
    )
    if password is not None:
      statement += sql.SQL(" PASSWORD {}").format(sql.Literal(password))
    cursor.execute(statement)

  for name, role in ROLES.items():
    for parent in role.parents:
      cursor.execute(
        sql.SQL("GRANT {} TO {}").format(sql.Identifier(parent), sql.Identifier(name))
      )


# TRUNCATE blocks CASCADE checks the privilege on every dependent table.
CORE_TABLE_PRIVILEGES: dict[str, tuple[LiteralString, ...]] = {
  "publication_snapshots": ("SELECT", "INSERT", "DELETE", "TRUNCATE"),
  "lexical_retries": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"),
  "semantic_index_targets": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"),
  "semantic_segments": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"),
  "media_features": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"),
  "feature_bindings": ("SELECT", "TRUNCATE"),
  "ai_cost_reservations": ("SELECT", "INSERT", "UPDATE"),
}
INTERNAL_FUNCTIONS = ("check_jwt()", "update_updated_at_column()", "memo_v1_key(text)")


def _reconcile_object_privileges(cursor: Cursor) -> None:
  protocol = sql.Identifier(PROTOCOL_SCHEMA)
  internal = sql.Identifier(INTERNAL_SCHEMA)
  denied = sql.SQL(", ").join(
    (sql.SQL("PUBLIC"), sql.Identifier(ANONYMOUS_ROLE), sql.Identifier(AUTHENTICATOR_ROLE))
  )

  def apply(statement: LiteralString) -> None:
    cursor.execute(
      sql.SQL(statement).format(
        protocol=protocol,
        internal=internal,
        denied=denied,
        authenticated=sql.Identifier(AUTHENTICATED_ROLE),
        core=sql.Identifier(CORE_RUNTIME_ROLE),
      )
    )

  apply("REVOKE ALL ON SCHEMA {protocol} FROM {denied}")
  apply("REVOKE ALL ON ALL TABLES IN SCHEMA {protocol} FROM {denied}")
  apply("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {protocol} FROM {denied}")
  apply("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {protocol} FROM {denied}")
  apply("GRANT USAGE ON SCHEMA {protocol} TO {authenticated}")
  apply("GRANT ALL ON ALL TABLES IN SCHEMA {protocol} TO {authenticated}")
  # Keep state as the only column directly writable by Core.
  apply("REVOKE UPDATE ON TABLE {protocol}.extensions FROM {authenticated}")
  apply(
    "GRANT UPDATE (nickname, config, state) "
    "ON TABLE {protocol}.extensions TO {authenticated}"
  )
  apply("GRANT UPDATE (state) ON TABLE {protocol}.extensions TO {core}")
  apply("GRANT ALL ON ALL SEQUENCES IN SCHEMA {protocol} TO {authenticated}")
  apply("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {protocol} TO {authenticated}")

  apply("REVOKE ALL ON ALL TABLES IN SCHEMA {internal} FROM {denied}, {authenticated}")
  apply("REVOKE ALL ON SCHEMA {internal} FROM {denied}")
  apply("GRANT USAGE ON SCHEMA {internal} TO {authenticated}")
  apply(
    "GRANT SELECT, INSERT, UPDATE, DELETE "
    "ON TABLE {internal}.retrieval_program_sessions TO {core}"
  )
  apply("GRANT SELECT ON TABLE {internal}.contract_state TO {authenticated}")
  for table, privileges in CORE_TABLE_PRIVILEGES.items():
    target = sql.Identifier(INTERNAL_SCHEMA, table)
    core = sql.Identifier(CORE_RUNTIME_ROLE)
    cursor.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM {}").format(target, core))
    rights = sql.SQL(", ").join(map(sql.SQL, privileges))
    cursor.execute(sql.SQL("GRANT {} ON TABLE {} TO {}").format(rights, target, core))
  apply("GRANT SELECT ON TABLE public.alembic_version TO {authenticated}")
  apply("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {internal} FROM {denied}")
  for function in INTERNAL_FUNCTIONS:
    cursor.execute(
      sql.SQL("GRANT EXECUTE ON FUNCTION {}.{} TO {}").format(
        internal, sql.SQL(function), sql.Identifier(AUTHENTICATED_ROLE)
      )
    )
  apply("REVOKE CREATE ON SCHEMA public FROM {denied}, {authenticated}")


def _reconcile_default_privileges(cursor, owner_role: str) -> None:
  prefix = sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} ").format(
    sql.Identifier(owner_role), sql.Identifier(PROTOCOL_SCHEMA)
  )
  for kind, privilege in (
    ("TABLES", "ALL"),
    ("SEQUENCES", "ALL"),
    ("FUNCTIONS", "EXECUTE"),
  ):
    rights = sql.SQL("{} ON {}").format(sql.SQL(privilege), sql.SQL(kind))
    cursor.execute(
      prefix
      + sql.SQL("REVOKE {} FROM PUBLIC, {}, {}").format(
        rights, sql.Identifier(ANONYMOUS_ROLE), sql.Identifier(AUTHENTICATOR_ROLE)
      )
    )
    cursor.execute(
      prefix + sql.SQL("GRANT {} TO {}").format(rights, sql.Identifier(AUTHENTICATED_ROLE))
    )


def provision_roles(
  secrets: RoleSecrets,
  database_url: DatabaseTarget = None,
) -> None:
  """Converge fixed principals and database-local privileges."""
  with database_cursor(database_url) as cursor:
    _reconcile_roles(cursor, secrets)
    cursor.execute(
      sql.SQL("SELECT owner_role FROM {}.contract_state WHERE singleton").format(
        sql.Identifier(INTERNAL_SCHEMA)
      )
    )
    owner_row = cursor.fetchone()
    if owner_row is None:
      raise RuntimeError("database contract owner is not initialized")
    owner_role = owner_row[0]
    _reconcile_object_privileges(cursor)
    _reconcile_default_privileges(cursor, owner_role)
