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


def pytest_configure() -> None:
  from app.settings import settings

  if settings.database_url != settings.use_psycopg_driver(database_url):
    raise pytest.UsageError(
      "App loaded another database. Restart pytest without preloading app.settings."
    )


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
  """Check a live model's inputs before even module-scoped downloads can start."""
  marker = item.get_closest_marker("acceptance")
  if not marker or not marker.args:
    return
  required = ("INKCRE_TEST_DATABASE_URL", *marker.args)
  if missing := [name for name in required if not os.getenv(name)]:
    pytest.skip("Missing " + ", ".join(missing))

  from sqlalchemy import text
  from tests.database import TEST_ENGINE

  with TEST_ENGINE.connect() as db:
    occupied = db.scalar(
      text("""
        SELECT EXISTS(TABLE inkcre.blocks) OR EXISTS(TABLE inkcre.storage_blobs)
            OR EXISTS(TABLE inkcre.jobs) OR EXISTS(TABLE inkcre.sources)
            OR EXISTS(TABLE inkcre.crons)
      """)
    )
  if occupied:
    pytest.fail(
      "Real model acceptance requires an empty disposable database. Use --isolated."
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
def extension_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
  """Discover only the distributions installed by this test."""
  from functools import partial
  from importlib import metadata

  monkeypatch.setattr(
    metadata, "distributions", partial(metadata.distributions, path=[str(tmp_path)])
  )
  return tmp_path


@pytest.fixture
def anyio_backend():
  return "asyncio"


@pytest.fixture
def async_runner(application_core_scope):
  """Run async work inside a synchronous protocol client test."""
  import asyncio

  with asyncio.Runner() as runner:
    try:
      yield runner
    finally:
      runner.run(application_core_scope.engine.dispose())


@pytest.fixture
async def _database_pool():
  from app.core import CORE

  yield
  await CORE.engine.dispose()


@pytest.fixture(scope="session")
def _test_cluster() -> str:
  """Check both roles on the selected cluster, even for historical migration tests."""
  from secrets import randbits

  from sqlalchemy import text

  from app.database_contract.connection import database_connection
  from tests.database import TEST_ENGINE

  if not os.getenv("INKCRE_TEST_DATABASE_URL"):
    pytest.skip("select a disposable database or use pdm run test:database --isolated")
  with TEST_ENGINE.connect() as runtime:
    name = runtime.execute(text("SELECT current_database()")).scalar_one()
    if owner_url := os.getenv("MIGRATION_DATABASE_URL"):
      # A transaction-scoped lock identifies one database even through separate tunnels.
      key = randbits(63)
      runtime.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
      with database_connection(owner_url) as owner:
        probe = owner.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,))
        if probe.fetchone() != (False,):
          pytest.exit(
            "测试和迁移角色必须连接同一独占库。可改用 pdm run test:database --isolated",
            returncode=pytest.ExitCode.USAGE_ERROR,
          )
  return name


@pytest.fixture(scope="session")
def disposable_database(_test_cluster: str) -> str:
  """Fail once before a stale or uninitialized database can be cleared."""
  from alembic.runtime.migration import MigrationContext
  from app.database_contract.migration import get_repository_heads
  from tests.database import TEST_ENGINE

  with TEST_ENGINE.connect() as db:
    current = tuple(sorted(MigrationContext.configure(db).get_current_heads()))
  expected = get_repository_heads()
  if current != expected:
    pytest.exit(
      f"测试库 {_test_cluster!r} 的迁移版本与源码不符。"
      f"实际为 {', '.join(current) or '未初始化'}，需要 {', '.join(expected)}。"
      "可改用 pdm run test:database --isolated。若要升级自备测试库，"
      "请先确认整个 PostgreSQL 实例独占，按 "
      "docs/40-deployment/development-environment.md 中的说明初始化角色和权限。",
      returncode=pytest.ExitCode.USAGE_ERROR,
    )
  return _test_cluster


@pytest.fixture(autouse=True)
def application_core_scope(request: pytest.FixtureRequest):
  if request.node.get_closest_marker("database"):
    if not os.getenv("MIGRATION_DATABASE_URL"):
      pytest.skip("run pdm run test:database --isolated for disposable PostgreSQL")
    # Historical fixtures migrate a new database from an explicit revision.
    historical = "historical_database" in request.fixturenames
    request.getfixturevalue("_test_cluster" if historical else "disposable_database")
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
def seed_record(request: pytest.FixtureRequest, application_core_scope):
  """Commit prerequisite rows and remove them in reverse dependency order."""
  from sqlmodel import SQLModel
  from tests.database import TestSession

  # Database tests require both URLs via application_core_scope. The opt-in
  # provider suites use only the explicitly selected disposable runtime database.
  if not (
    request.node.get_closest_marker("database")
    or (
      request.node.get_closest_marker("acceptance")
      and os.getenv("INKCRE_TEST_DATABASE_URL")
    )
  ):
    pytest.fail("database fixtures require an explicitly selected test database")
  created: list[SQLModel] = []

  def insert[T: SQLModel](record: T) -> T:
    with TestSession.begin() as db:
      db.add(record)
    created.append(record)
    return record

  yield insert
  if created:
    with TestSession.begin() as db:
      for row in reversed(created):
        db.delete(row)
        db.flush()


@pytest.fixture
async def program_sessions(seed_record):
  """Only remove sessions opened by this test, including after a failed assertion."""
  from uuid import UUID
  from sqlmodel import col, delete
  from inkcre_core.business.retrieval_program import close_retrieval_pool
  from inkcre_core.schemas.retrieval_session import RetrievalSession
  from tests.database import TestSession

  sessions: set[UUID] = set()
  yield sessions
  try:
    await close_retrieval_pool()
  finally:
    with TestSession.begin() as db:
      db.connection().execute(
        delete(RetrievalSession).where(col(RetrievalSession.id).in_(sessions))
      )


@pytest.fixture
def create_storage(seed_record):
  from inkcre_core.schemas.info_base.storage import StorageModel

  def create(kind: str, **config) -> int:
    storage = seed_record(StorageModel(type=kind, config=config))
    assert storage.id is not None
    return storage.id

  return create


@pytest.fixture
def create_model(seed_record):
  from inkcre_core.schemas.ai import AIModelCapability, AIModelModel, AIProviderModel

  def create(
    *capabilities: AIModelCapability,
    dialect: str = "core.openai-compatible.v1",
    native_model_id: str = "offline-model",
    provider_name: str = "Test provider",
    config: dict[str, object] | None = None,
  ) -> AIModelModel:
    provider = seed_record(
      AIProviderModel(
        name=provider_name,
        dialect=dialect,
        config={"api_key": "unused", "base_url": "http://127.0.0.1:1/v1"}
        if config is None
        else config,
      )
    )
    assert provider.id is not None
    return seed_record(
      AIModelModel(
        provider=provider.id,
        native_model_id=native_model_id,
        capabilities=capabilities,
      )
    )

  return create


@pytest.fixture
def empty_graph(seed_record, request: pytest.FixtureRequest):
  """Isolate committed graph effects in the explicitly disposable test database."""
  from sqlalchemy import text
  from tests.database import TestSession, isolated_corpus

  if (marker := request.node.get_closest_marker("acceptance")) and marker.args:
    with isolated_corpus():
      yield
    return

  def clear():
    with TestSession.begin() as db:
      # A leaked async transaction cannot finish while this sync fixture is blocked.
      db.connection().execute(text("SET LOCAL lock_timeout = '5s'"))
      db.connection().execute(
        text("TRUNCATE inkcre.blocks, inkcre.storage_blobs, inkcre.jobs CASCADE")
      )

  clear()
  yield
  # Remove graph references before seed_record deletes their targets.
  clear()


@pytest.fixture
async def embedding_profile(empty_graph, create_model, seed_record):
  from tests.database import isolated_config
  from inkcre_core.business.deployment_config import DeploymentConfigService
  from inkcre_core.business.semantic_retrieval import (
    SEMANTIC_RETRIEVAL_CONFIG_KEY,
    SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
  )
  from inkcre_core.schemas.ai import EmbeddingCapability, EmbeddingProfileModel

  model = create_model(
    EmbeddingCapability(input_modalities=("text",), output_modalities=("vector",)),
  )
  profile = seed_record(EmbeddingProfileModel(ai_model=model.id, dimensions=3))
  assert profile.id is not None
  with isolated_config(SEMANTIC_RETRIEVAL_CONFIG_KEY):
    await DeploymentConfigService.replace(
      SEMANTIC_RETRIEVAL_CONFIG_KEY,
      SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
      {"default_profile": profile.id},
    )
    yield profile
