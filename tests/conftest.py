"""Hermetic process environment for the repository test suite."""

import os
from pathlib import Path
import runpy

import pytest


database_url = os.environ.get(
  "INKCRE_TEST_DATABASE_URL",
  "postgresql+psycopg://test:test@127.0.0.1:1/test",
)

os.environ.update(
  {
    "INKCRE_ENV_FILE": "",
    "DATABASE_URL": database_url,
    "JWT_SECRET": "test-only-jwt-secret-at-least-32-bytes",
    "OBSRV__LOGGING_BACKEND": "none",
    "SKIP_EXTENSION_START": "1",
  }
)


@pytest.fixture(scope="session")
def semantic_content_assets() -> Path:
  """Generate ignored real-format samples only when a test module needs them."""
  asset_directory = Path(__file__).parent / "assets" / "semantic-content"
  namespace = runpy.run_path(
    str(asset_directory / "generate_assets.py"),
    run_name="semantic_content_asset_generator",
  )
  generate = namespace["main"]
  if not callable(generate):
    raise RuntimeError("semantic-content asset generator has no callable main")
  generate()
  return asset_directory


@pytest.fixture
def anyio_backend():
  return "asyncio"


@pytest.fixture
async def _database_pool():
  from app.core import CORE

  yield
  await CORE.engine.dispose()


@pytest.fixture(autouse=True)
def application_core_scope(request: pytest.FixtureRequest):
  if request.node.get_closest_marker("database") and not (
    os.getenv("INKCRE_TEST_DATABASE_URL") and os.getenv("MIGRATION_DATABASE_URL")
  ):
    pytest.skip("requires explicit runtime and owner URLs for disposable PostgreSQL")
  from app.core import CORE

  with CORE.bind():
    # Dispose pooled connections on the same loop that created them.
    if "anyio_backend" in request.fixturenames:
      request.getfixturevalue("_database_pool")
    yield CORE


@pytest.fixture
async def job_execution(anyio_backend):
  from inkcre_core.business.job import JobManager

  JobManager.start()
  try:
    yield
  finally:
    await JobManager.shutdown()


@pytest.fixture
def create_storage():
  """Track only the temporary storage targets this test creates."""
  from tests.database import TestSession
  from inkcre_core.schemas.info_base.storage import StorageModel

  created: list[StorageModel] = []

  def create(kind: str, **config) -> int:
    record = StorageModel(type=kind, config=config)
    with TestSession() as db, db.begin():
      db.add(record)
    created.append(record)
    assert record.id is not None
    return record.id

  yield create
  if created:
    with TestSession() as db, db.begin():
      for record in reversed(created):
        db.delete(record)


@pytest.fixture
def empty_graph(request: pytest.FixtureRequest, application_core_scope, create_storage):
  """Isolate committed graph effects in the explicitly disposable test database."""
  from sqlalchemy import text
  from tests.database import TestSession

  # application_core_scope checks both database URLs for marked tests.
  if request.node.get_closest_marker("database") is None:
    pytest.fail("empty_graph requires the database marker")

  def clear():
    application_core_scope.sources.clear()
    with TestSession() as db, db.begin():
      # A leaked async transaction cannot finish while this sync fixture is blocked.
      db.connection().execute(text("SET LOCAL lock_timeout = '5s'"))
      db.connection().execute(
        text("TRUNCATE inkcre.blocks, inkcre.storage_blobs, inkcre.jobs CASCADE")
      )

  clear()
  yield
  # Blocks and Sources must be removed before create_storage drops their targets.
  clear()
