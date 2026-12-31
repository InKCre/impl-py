from typing import Annotated

from pydantic import AfterValidator
from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import NullPool

from inkcre_core.environment import EnvironmentSettings


def use_psycopg_driver(url: str) -> str:
  """Normalize only the driver name. Leave encoded components and query strings intact."""
  scheme, separator, rest = url.partition("://")
  if separator and scheme in {"postgres", "postgresql", "postgresql+psycopg2"}:
    return "postgresql+psycopg://" + rest
  return url


DatabaseURL = Annotated[str, AfterValidator(use_psycopg_driver)]


class MigrationSettings(EnvironmentSettings):
  """Resolve Alembic's owner connection without requiring application credentials."""

  database_url: DatabaseURL | None = None
  migration_database_url: DatabaseURL | None = None


def get_migration_database_url() -> str:
  settings = MigrationSettings.from_environment()
  selected = settings.migration_database_url or settings.database_url
  if not selected or not selected.strip():
    raise ValueError("DATABASE_URL or MIGRATION_DATABASE_URL is required")
  return selected


def migration_engine() -> Engine:
  return create_engine(get_migration_database_url(), poolclass=NullPool)
