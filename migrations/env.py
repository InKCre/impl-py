from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection, event

from migrations.metadata import get_target_metadata, include_protocol_object
from migrations.settings import get_migration_database_url, migration_engine


config = context.config
existing = config.attributes.get("connection")
if config.config_file_name is not None and existing is None:
  fileConfig(config.config_file_name)


# f22c147a6702 can fail before the corrected trigger in a2972297d020 is reached.
# Limit the compatibility filter to that released backfill, never modify source rows.
_BINDING_BACKFILL = """
    INSERT INTO inkcre_internal.feature_bindings(relation,owner,part,role,fields)
    SELECT r.id,r.from_,r.to_,b.role,b.fields
    FROM inkcre.relations r CROSS JOIN LATERAL inkcre_internal.feature_binding(r.content) b
""".strip()


def _complete_bindings(_connection, _cursor, statement, parameters, *_):
  if statement.strip() == _BINDING_BACKFILL:
    statement += " WHERE r.from_ IS NOT NULL AND r.to_ IS NOT NULL"
  return statement, parameters


def run_migrations(connection: Connection | None = None) -> None:
  """Respect the caller's transaction when invoked as part of database setup."""
  context.configure(
    connection=connection,
    url=get_migration_database_url() if connection is None else None,
    target_metadata=get_target_metadata(),
    include_object=include_protocol_object,
    include_schemas=True,
    literal_binds=connection is None,
    dialect_opts={"paramstyle": "named"} if connection is None else None,
  )
  with context.begin_transaction():
    if connection is None:
      context.run_migrations()
      return
    # On PostgreSQL 18 the planner can fold the JSON cast before the guard
    # in the released f22c147a6702 backfill. Keep its argument parameterized.
    if (connection.dialect.server_version_info or ()) >= (18,):
      connection.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
    event.listen(connection, "before_cursor_execute", _complete_bindings, retval=True)
    try:
      context.run_migrations()
    finally:
      event.remove(connection, "before_cursor_execute", _complete_bindings)


if context.is_offline_mode():
  run_migrations()
elif existing is not None:
  run_migrations(existing)
else:
  with migration_engine().connect() as connection:
    run_migrations(connection)
