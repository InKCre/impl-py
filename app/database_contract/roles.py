from dataclasses import dataclass
import os

from psycopg import sql

from .connection import database_connection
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
    missing = [
      name
      for name, value in (
        ("POSTGREST_DATABASE_PASSWORD", authenticator),
        ("CORE_DATABASE_PASSWORD", core_runtime),
      )
      if not value
    ]
    if missing:
      raise ValueError(f"missing runtime database secret: {', '.join(missing)}")
    for name, value in (
      ("POSTGREST_DATABASE_PASSWORD", authenticator),
      ("CORE_DATABASE_PASSWORD", core_runtime),
    ):
      if len(value.encode()) < MINIMUM_DATABASE_PASSWORD_BYTES:
        raise ValueError(f"{name} must be at least 32 bytes")
    return cls(
      authenticator_password=authenticator,
      core_runtime_password=core_runtime,
    )


def _role_attributes(cursor, role_name: str) -> tuple[bool, ...] | None:
  cursor.execute(
    """
    SELECT
      rolcanlogin,
      rolinherit,
      rolsuper,
      rolcreatedb,
      rolcreaterole,
      rolreplication,
      rolbypassrls
    FROM pg_roles
    WHERE rolname = %s
    """,
    (role_name,),
  )
  return cursor.fetchone()


def _role_attribute_sql(*, login: bool, inherit: bool) -> sql.Composed:
  return sql.SQL(
    "{} {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
  ).format(
    sql.SQL("LOGIN" if login else "NOLOGIN"),
    sql.SQL("INHERIT" if inherit else "NOINHERIT"),
  )


def _ensure_role(
  cursor,
  role_name: str,
  *,
  login: bool,
  inherit: bool,
  password: str | None = None,
) -> bool:
  if _role_attributes(cursor, role_name) is not None:
    return False
  statement = sql.SQL("CREATE ROLE {} WITH {}").format(
    sql.Identifier(role_name),
    _role_attribute_sql(login=login, inherit=inherit),
  )
  if password is not None:
    statement += sql.SQL(" PASSWORD {}").format(sql.Literal(password))
  cursor.execute(statement)
  return True


def _set_role_attributes(
  cursor,
  role_name: str,
  *,
  login: bool,
  inherit: bool,
  password: str | None = None,
) -> None:
  expected = (login, inherit, False, False, False, False, False)
  if _role_attributes(cursor, role_name) == expected:
    if password is not None:
      cursor.execute(
        sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(
          sql.Identifier(role_name),
          sql.Literal(password),
        )
      )
    return
  statement = sql.SQL("ALTER ROLE {} WITH {}").format(
    sql.Identifier(role_name),
    _role_attribute_sql(login=login, inherit=inherit),
  )
  if password is not None:
    statement += sql.SQL(" PASSWORD {}").format(sql.Literal(password))
  cursor.execute(statement)


def _revoke_parent_memberships(cursor, member_role: str) -> None:
  cursor.execute(
    """
    SELECT parent.rolname
    FROM pg_auth_members AS membership
    JOIN pg_roles AS parent ON parent.oid = membership.roleid
    JOIN pg_roles AS member ON member.oid = membership.member
    WHERE member.rolname = %s
    """,
    (member_role,),
  )
  for (parent_role,) in cursor.fetchall():
    cursor.execute(
      sql.SQL("REVOKE {} FROM {}").format(
        sql.Identifier(parent_role),
        sql.Identifier(member_role),
      )
    )


def _grant_membership(cursor, granted_role: str, member_role: str) -> None:
  cursor.execute(
    sql.SQL("GRANT {} TO {}").format(
      sql.Identifier(granted_role),
      sql.Identifier(member_role),
    )
  )


def _reconcile_object_privileges(cursor) -> None:
  protocol = sql.Identifier(PROTOCOL_SCHEMA)
  internal = sql.Identifier(INTERNAL_SCHEMA)
  authenticated = sql.Identifier(AUTHENTICATED_ROLE)
  anonymous = sql.Identifier(ANONYMOUS_ROLE)
  authenticator = sql.Identifier(AUTHENTICATOR_ROLE)
  denied = (sql.SQL("PUBLIC"), anonymous, authenticator)

  for target in denied:
    cursor.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(protocol, target))
    for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
      cursor.execute(
        sql.SQL("REVOKE ALL ON ALL {} IN SCHEMA {} FROM {}").format(
          sql.SQL(kind), protocol, target
        )
      )

  cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(protocol, authenticated))
  cursor.execute(
    sql.SQL("GRANT ALL ON ALL TABLES IN SCHEMA {} TO {}").format(protocol, authenticated)
  )
  # Extension writes are column-scoped. Preserve the separate direct Core grant.
  extensions = sql.SQL("{}.extensions").format(protocol)
  cursor.execute(
    sql.SQL("REVOKE UPDATE ON TABLE {} FROM {}").format(extensions, authenticated)
  )
  cursor.execute(
    sql.SQL("GRANT UPDATE (nickname, config) ON TABLE {} TO {}").format(
      extensions, authenticated
    )
  )
  for target in (sql.Identifier(CORE_RUNTIME_ROLE), authenticated):
    cursor.execute(
      sql.SQL("GRANT UPDATE (state) ON TABLE {} TO {}").format(extensions, target)
    )
  cursor.execute(
    sql.SQL("GRANT ALL ON ALL SEQUENCES IN SCHEMA {} TO {}").format(protocol, authenticated)
  )
  cursor.execute(
    sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {} TO {}").format(
      protocol, authenticated
    )
  )

  for target in (*denied, authenticated):
    cursor.execute(
      sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM {}").format(internal, target)
    )
  restricted = sql.SQL(", ").join(denied)
  cursor.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(internal, restricted))
  cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(internal, authenticated))
  cursor.execute(
    sql.SQL(
      "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {}.retrieval_program_sessions TO {}"
    ).format(internal, sql.Identifier(CORE_RUNTIME_ROLE))
  )
  cursor.execute(
    sql.SQL("GRANT SELECT ON TABLE {}.contract_state TO {}").format(internal, authenticated)
  )
  cursor.execute(
    sql.SQL("GRANT SELECT, TRUNCATE ON TABLE {}.feature_bindings TO {}").format(
      internal, sql.Identifier(CORE_RUNTIME_ROLE)
    )
  )
  for name in ("semantic_index_targets", "semantic_segments", "media_features"):
    cursor.execute(
      sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE {}.{} TO {}").format(
        internal, sql.Identifier(name), sql.Identifier(CORE_RUNTIME_ROLE)
      )
    )
  for statement in (
    "REVOKE ALL ON TABLE {}.ai_cost_reservations FROM {}",
    "GRANT SELECT, INSERT, UPDATE ON TABLE {}.ai_cost_reservations TO {}",
  ):
    cursor.execute(sql.SQL(statement).format(internal, sql.Identifier(CORE_RUNTIME_ROLE)))
  cursor.execute(
    sql.SQL("REVOKE ALL ON TABLE {}.publication_snapshots FROM {}").format(
      internal, sql.Identifier(CORE_RUNTIME_ROLE)
    )
  )
  # Core can reset the graph with TRUNCATE blocks CASCADE. PostgreSQL
  # checks the same privilege on each dependent table, including this cache.
  cursor.execute(
    sql.SQL(
      "GRANT SELECT, INSERT, DELETE, TRUNCATE ON TABLE {}.publication_snapshots TO {}"
    ).format(internal, sql.Identifier(CORE_RUNTIME_ROLE))
  )
  cursor.execute(
    sql.SQL("GRANT SELECT ON TABLE public.alembic_version TO {}").format(authenticated)
  )
  cursor.execute(
    sql.SQL("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {} FROM {}").format(internal, restricted)
  )
  for function in ("check_jwt()", "update_updated_at_column()", "memo_v1_key(text)"):
    cursor.execute(
      sql.SQL("GRANT EXECUTE ON FUNCTION {}.{} TO {}").format(
        internal, sql.SQL(function), authenticated
      )
    )
  cursor.execute(
    sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}, {}").format(restricted, authenticated)
  )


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
  database_url: str | None = None,
) -> None:
  """Converge fixed principals and database-local privileges."""
  # Only the two login roles have a password. Only Core inherits its memberships.
  roles = (
    (AUTHENTICATED_ROLE, False, None),
    (ANONYMOUS_ROLE, False, None),
    (AUTHENTICATOR_ROLE, False, secrets.authenticator_password),
    (CORE_RUNTIME_ROLE, True, secrets.core_runtime_password),
  )
  with database_connection(database_url) as connection, connection.cursor() as cursor:
    for role, inherit, password in roles:
      _ensure_role(
        cursor, role, login=password is not None, inherit=inherit, password=password
      )
    for role, _, _ in roles:
      _revoke_parent_memberships(cursor, role)
    for role, inherit, password in roles:
      _set_role_attributes(
        cursor, role, login=password is not None, inherit=inherit, password=password
      )
    _grant_membership(cursor, AUTHENTICATED_ROLE, AUTHENTICATOR_ROLE)
    _grant_membership(cursor, AUTHENTICATED_ROLE, CORE_RUNTIME_ROLE)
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
