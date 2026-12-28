from collections.abc import Generator
from contextlib import contextmanager

import psycopg

from migrations.settings import get_migration_database_url, use_psycopg_driver
from inkcre_core.libs.obsrv.database_traffic import observe_direct_connection


def normalized_database_url(database_url: str | None = None) -> str:
  """Return the migration URL using the installed psycopg driver."""
  if database_url is None:
    return get_migration_database_url()
  if not database_url.strip():
    raise ValueError("DATABASE_URL is required")
  return use_psycopg_driver(database_url)


def psycopg_database_url(database_url: str | None = None) -> str:
  """Return a libpq-compatible URL without SQLAlchemy's driver marker."""
  return normalized_database_url(database_url).replace(
    "postgresql+psycopg://",
    "postgresql://",
    1,
  )


@contextmanager
def database_connection(
  database_url: str | None = None,
  *,
  connect_timeout: int | None = None,
  autocommit: bool = False,
) -> Generator[psycopg.Connection, None, None]:
  """Open a short-lived transaction-capable psycopg connection."""
  with (
    psycopg.connect(
      psycopg_database_url(database_url),
      connect_timeout=connect_timeout,
      autocommit=autocommit,
    ) as connection,
    observe_direct_connection(connection),
  ):
    yield connection
