"""Each historical migration scenario owns a separate database on the test cluster."""

from collections.abc import Iterator
import os
from pathlib import Path
import uuid

from alembic.config import Config
import psycopg
from psycopg import sql
import pytest
from sqlalchemy.engine import make_url

from app.database_contract.connection import normalized_database_url, psycopg_database_url


@pytest.fixture
def historical_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Config, str]]:
  owner_url = normalized_database_url(os.environ["MIGRATION_DATABASE_URL"])
  database = f"inkcre_migration_{uuid.uuid4().hex}"
  database_url = (
    make_url(owner_url)
    .difference_update_query(["dbname"])
    .set(database=database)
    .render_as_string(hide_password=False)
  )
  project = Path(__file__).resolve().parents[2]
  # Loading CLI logging here disables existing loggers throughout the test process.
  config = Config()
  config.set_main_option("script_location", str(project / "migrations"))

  with psycopg.connect(psycopg_database_url(owner_url), autocommit=True) as owner:
    owner.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
  try:
    monkeypatch.setenv("MIGRATION_DATABASE_URL", database_url)
    yield config, database_url
  finally:
    with psycopg.connect(psycopg_database_url(owner_url), autocommit=True) as owner:
      owner.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))
