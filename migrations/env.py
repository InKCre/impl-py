from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection

from migrations.metadata import get_target_metadata, include_protocol_object
from migrations.settings import get_migration_database_url, migration_engine


config = context.config
existing = config.attributes.get("connection")
if config.config_file_name is not None and existing is None:
  fileConfig(config.config_file_name)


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
    context.run_migrations()


if context.is_offline_mode():
  run_migrations()
elif existing is not None:
  run_migrations(existing)
else:
  with migration_engine().connect() as connection:
    run_migrations(connection)
