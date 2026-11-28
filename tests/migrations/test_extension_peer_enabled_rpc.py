"""Disposable PostgreSQL proof for Peer-scoped Extension participation v2."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace
import uuid

import psycopg
import pytest
import sqlalchemy
import sqlalchemy.exc
import sqlmodel
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inkcre_core import Core
from inkcre_core.business.cron import CronManager
from app.business.extension.errors import ExtensionStateConflictError
from app.business.extension.main import ExtensionHost
from app.business.extension.state import ExtensionStateService
from inkcre_core.business.job import JobManager
from inkcre_core.business.source import SOURCE_COLLECT_JOB_TYPE, SourceManager
from inkcre_core.persistence.extension import uow as extension_uow
from inkcre_core.persistence.extension.repository import ExtensionRepository
from inkcre_core.schemas.extension import ExtensionModel, ExtensionPeerParticipationModel
from inkcre_core.schemas.peer import PeerModel
from inkcre_core.schemas.cron import CronForm
from extensions.twitter.bookmark import Source as BookmarkSource


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CORE_PASSWORD = "core-runtime-contract-password-0001"  # noqa: S105 -- disposable test role
POSTGREST_PASSWORD = "postgrest-contract-password-0001"  # noqa: S105 -- disposable test role


@pytest.fixture(scope="module")
def postgres_connection_info(tmp_path_factory) -> Iterator[dict[str, object]]:
  initdb = shutil.which("initdb")
  pg_ctl = shutil.which("pg_ctl")
  postgres = shutil.which("postgres")
  if initdb is None or pg_ctl is None or postgres is None:
    pytest.skip("disposable PostgreSQL binaries are unavailable")
  root = tmp_path_factory.mktemp("extension-participation-postgres")
  data = root / "data"
  with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
  initialized = subprocess.run(  # noqa: S603 -- resolved local test binary
    [initdb, "--pgdata", str(data), "--auth=trust", "--no-locale", "--encoding=UTF8"],
    check=False,
    capture_output=True,
    text=True,
  )
  assert initialized.returncode == 0, initialized.stderr
  started = subprocess.run(  # noqa: S603 -- stops only this disposable cluster
    [
      pg_ctl,
      "--pgdata",
      str(data),
      "--options",
      f"-F -h 127.0.0.1 -p {port}",
      "--log",
      str(root / "postgres.log"),
      "--wait",
      "start",
    ],
    check=False,
    capture_output=True,
    text=True,
  )
  assert started.returncode == 0, started.stderr
  try:
    yield {"host": "127.0.0.1", "port": port, "dbname": "postgres"}
  finally:
    subprocess.run(  # noqa: S603 -- stops only this disposable cluster
      [pg_ctl, "--pgdata", str(data), "--wait", "stop"],
      check=False,
      capture_output=True,
      text=True,
    )


def _environment(database_url: str) -> dict[str, str]:
  return {
    **os.environ,
    "INKCRE_ENV_FILE": "",
    "DATABASE_URL": database_url,
    "MIGRATION_DATABASE_URL": database_url,
    "CORE_DATABASE_PASSWORD": CORE_PASSWORD,
    "POSTGREST_DATABASE_PASSWORD": POSTGREST_PASSWORD,
  }


def _database_url(info: dict[str, object], database: str) -> str:
  return f"postgresql+psycopg://127.0.0.1:{info['port']}/{database}"


@pytest.fixture(scope="module")
def setup_domain_engine(postgres_connection_info):
  database = "extension_participation_domains"
  with psycopg.connect(**postgres_connection_info, autocommit=True) as connection:
    connection.execute(f"CREATE DATABASE {database}")
  database_url = _database_url(postgres_connection_info, database)
  migrated = subprocess.run(
    [sys.executable, "-m", "alembic", "upgrade", "head"],
    cwd=PROJECT_ROOT,
    env=_environment(database_url),
    check=False,
    capture_output=True,
    text=True,
  )
  assert migrated.returncode == 0, migrated.stderr
  provisioned = subprocess.run(
    [sys.executable, "scripts/database.py", "provision-roles"],
    cwd=PROJECT_ROOT,
    env=_environment(database_url),
    check=False,
    capture_output=True,
    text=True,
  )
  assert provisioned.returncode == 0, provisioned.stderr
  engine = sqlalchemy.create_engine(database_url)
  try:
    yield engine
  finally:
    engine.dispose()


@pytest.fixture(scope="module")
def legacy_migration_database(postgres_connection_info):
  database = "extension_participation_legacy"
  with psycopg.connect(**postgres_connection_info, autocommit=True) as connection:
    connection.execute(f"CREATE DATABASE {database}")
  database_url = _database_url(postgres_connection_info, database)
  environment = _environment(database_url)
  migrated = subprocess.run(
    [sys.executable, "-m", "alembic", "upgrade", "3d9593b0c855"],
    cwd=PROJECT_ROOT,
    env=environment,
    check=False,
    capture_output=True,
    text=True,
  )
  assert migrated.returncode == 0, migrated.stderr
  peer_id = uuid.uuid4()
  with psycopg.connect(**postgres_connection_info, dbname=database) as connection:
    connection.execute(
      "INSERT INTO inkcre.peers (id, name, config_schema) "
      "VALUES (%s, 'legacy-peer', '{}'::jsonb)",
      (peer_id,),
    )
    connection.execute(
      "INSERT INTO inkcre.extensions "
      "(name, version, enabled, config, state, config_schema) "
      "VALUES ('inkcre/legacy', '0.7.4', '{}'::uuid[], "
      "'{\"shared\":true}'::jsonb, '{}'::jsonb, "
      '\'{"type":"object"}\'::jsonb)'
    )
    connection.execute(
      "UPDATE inkcre.extensions SET state = '{\"progress\":4}'::jsonb "
      "WHERE name = 'inkcre/legacy'"
    )
    connection.execute(
      "UPDATE inkcre.extensions SET enabled = ARRAY[%s]::uuid[] "
      "WHERE name = 'inkcre/legacy'",
      (peer_id,),
    )
    connection.execute(
      "INSERT INTO inkcre.extensions (name, version, enabled) "
      "VALUES ('inkcre/disabled', '0.2.0', '{}'::uuid[])"
    )
  yield postgres_connection_info, database, database_url, peer_id, environment


def test_upgrade_preserves_shared_state_and_exact_unresolved_legacy_pin(
  legacy_migration_database,
):
  info, database, database_url, peer_id, environment = legacy_migration_database
  migrated = subprocess.run(
    [sys.executable, "-m", "alembic", "upgrade", "head"],
    cwd=PROJECT_ROOT,
    env=environment,
    check=False,
    capture_output=True,
    text=True,
  )
  assert migrated.returncode == 0, migrated.stderr
  with psycopg.connect(**info, dbname=database) as connection:
    participation = connection.execute(
      "SELECT distribution, version, enabled, config_schema "
      "FROM inkcre.extension_peer_participations "
      "WHERE name = 'inkcre/legacy' AND peer_id = %s",
      (peer_id,),
    ).fetchone()
    legacy_snapshot_schema = connection.execute(
      "SELECT config_schema FROM inkcre_internal.extension_legacy_snapshots "
      "WHERE name = 'inkcre/legacy'"
    ).fetchone()
    shared = connection.execute(
      "SELECT config, state FROM inkcre.extensions WHERE name = 'inkcre/legacy'"
    ).fetchone()
    disabled_rows = connection.execute(
      "SELECT count(*) FROM inkcre.extension_peer_participations "
      "WHERE name = 'inkcre/disabled'"
    ).fetchone()
  assert participation == (None, "0.7.4", True, None)
  assert legacy_snapshot_schema == ({"type": "object"},)
  assert shared == ({"shared": True}, {"progress": 4})
  assert disabled_rows == (0,)
  with psycopg.connect(**info, dbname=database, autocommit=True) as connection:
    connection.execute("SET ROLE authenticated")
    with pytest.raises(psycopg.errors.CheckViolation):
      connection.execute(
        "UPDATE inkcre.extension_peer_participations "
        'SET config_schema = \'{"type":"object"}\'::jsonb '
        "WHERE name = 'inkcre/legacy' AND peer_id = %s",
        (peer_id,),
      )


def test_enabled_legacy_resolution_preserves_exact_pin_and_null_schema(
  setup_domain_engine, monkeypatch
):
  import asyncio
  from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

  peer_id = uuid.uuid4()
  name = f"inkcre/legacy-{peer_id.hex}"
  with sqlmodel.Session(setup_domain_engine) as session:
    session.add(PeerModel(id=peer_id, name="legacy-resolution-test"))
    session.add(
      ExtensionModel(
        name=name,
        config={"shared": True},
        state={"progress": 4},
      )
    )
    session.add(
      ExtensionPeerParticipationModel(
        name=name,
        peer_id=peer_id,
        distribution=None,
        version="0.7.4",
        enabled=True,
        config_schema=None,
      )
    )
    session.commit()
  with setup_domain_engine.begin() as connection:
    connection.exec_driver_sql(
      "INSERT INTO inkcre_internal.extension_legacy_snapshots "
      "(name, version, enabled, config_schema) "
      "VALUES (%s, '0.7.4', ARRAY[%s]::uuid[], %s)",
      (name, peer_id, '{"type":"object"}'),
    )

  engine = create_async_engine(setup_domain_engine.url)
  monkeypatch.setattr(extension_uow, "AsyncSessionFactory", async_sessionmaker(engine))
  store = ExtensionStateService()

  async def scenario():
    resolved = await store.resolve_legacy_python_participation(peer_id, name, "0.7.4")
    assert (resolved.distribution, resolved.version, resolved.enabled) == (
      "python",
      "0.7.4",
      True,
    )
    assert resolved.config_schema is None
    with setup_domain_engine.connect() as connection:
      assert connection.exec_driver_sql(
        "SELECT distribution, version, enabled, config_schema IS NULL "
        "FROM inkcre.extension_peer_participations "
        "WHERE name = %s AND peer_id = %s",
        (name, peer_id),
      ).one() == ("python", "0.7.4", True, True)
      assert connection.exec_driver_sql(
        "SELECT config, state FROM inkcre.extensions WHERE name = %s",
        (name,),
      ).one() == ({"shared": True}, {"progress": 4})
      assert connection.exec_driver_sql(
        "SELECT version, enabled, config_schema "
        "FROM inkcre_internal.extension_legacy_snapshots WHERE name = %s",
        (name,),
      ).one() == ("0.7.4", [peer_id], {"type": "object"})

    with pytest.raises(ExtensionStateConflictError, match="legacy selection changed"):
      await store.resolve_legacy_python_participation(peer_id, name, "0.7.3")
    with pytest.raises(ExtensionStateConflictError, match="Cannot change"):
      await store.select_participation(peer_id, name, "module_federation", "0.7.4")
    current = await store.get_participation(peer_id, name)
    assert current is not None
    assert (current.distribution, current.version, current.enabled) == (
      "python",
      "0.7.4",
      True,
    )

  try:
    with asyncio.Runner() as runner:
      runner.run(scenario())
  finally:
    asyncio.run(engine.dispose())


def test_v2_acl_and_state_guards(setup_domain_engine, monkeypatch):
  peer_id = uuid.uuid4()
  name = f"inkcre/acl-{peer_id.hex}"
  with setup_domain_engine.connect().execution_options(
    isolation_level="AUTOCOMMIT"
  ) as connection:
    connection.exec_driver_sql(
      "INSERT INTO inkcre.peers (id, name) VALUES (%s, 'participation-test')",
      (peer_id,),
    )
    connection.exec_driver_sql("INSERT INTO inkcre.extensions (name) VALUES (%s)", (name,))
    connection.exec_driver_sql("SET ROLE authenticated")
    connection.exec_driver_sql(
      "INSERT INTO inkcre.extension_peer_participations "
      "(name, peer_id, distribution, version, enabled) "
      "VALUES (%s, %s, 'python', '1.2.3', false)",
      (name, peer_id),
    )
    connection.exec_driver_sql(
      "UPDATE inkcre.extensions SET state = '{\"shared\":true}'::jsonb WHERE name = %s",
      (name,),
    )
    with pytest.raises(sqlalchemy.exc.IntegrityError):
      connection.exec_driver_sql(
        "UPDATE inkcre.extensions SET state = '[]'::jsonb WHERE name = %s",
        (name,),
      )
    with pytest.raises(sqlalchemy.exc.ProgrammingError):
      connection.exec_driver_sql(
        "UPDATE inkcre.extensions SET name = 'inkcre/renamed' WHERE name = %s",
        (name,),
      )
    with pytest.raises(sqlalchemy.exc.ProgrammingError):
      connection.exec_driver_sql(
        "UPDATE inkcre.extensions SET version = '2.0.0' WHERE name = %s", (name,)
      )
    connection.exec_driver_sql("RESET ROLE")
    connection.exec_driver_sql("SET ROLE anonymous")
    with pytest.raises(sqlalchemy.exc.ProgrammingError):
      connection.exec_driver_sql(
        "UPDATE inkcre.extensions SET state = '{\"unsafe\":true}'::jsonb WHERE name = %s",
        (name,),
      )
    connection.exec_driver_sql("RESET ROLE")
    connection.exec_driver_sql("SET ROLE inkcre_core")
    with pytest.raises(sqlalchemy.exc.ProgrammingError):
      connection.exec_driver_sql(
        "UPDATE inkcre.extensions SET version = '2.0.0' WHERE name = %s", (name,)
      )
    connection.exec_driver_sql(
      "UPDATE inkcre.extensions SET state = '{\"ready\":true}'::jsonb WHERE name = %s",
      (name,),
    )
    connection.exec_driver_sql("RESET ROLE")
    with pytest.raises(sqlalchemy.exc.ProgrammingError):
      connection.exec_driver_sql("DELETE FROM inkcre.extensions WHERE name = %s", (name,))

  engine = create_async_engine(setup_domain_engine.url)
  monkeypatch.setattr(extension_uow, "AsyncSessionFactory", async_sessionmaker(engine))

  async def verify_shared_state():
    store = ExtensionStateService()
    assert await store.read_state(name) == {"shared": True}
    await store.mutate_state(name, lambda state: {**state, "native": True})
    assert await store.read_state(name) == {"shared": True, "native": True}

  try:
    with asyncio.Runner() as runner:
      runner.run(verify_shared_state())
  finally:
    asyncio.run(engine.dispose())


def test_peer_can_persist_its_own_distribution_format(setup_domain_engine, monkeypatch):
  peer_id = uuid.uuid4()
  name = f"inkcre/native-{peer_id.hex}"
  with sqlmodel.Session(setup_domain_engine) as session:
    session.add(PeerModel(id=peer_id, name="native-peer"))
    session.add(ExtensionModel(name=name))
    session.commit()
  engine = create_async_engine(setup_domain_engine.url)
  monkeypatch.setattr(extension_uow, "AsyncSessionFactory", async_sessionmaker(engine))

  async def scenario():
    store = ExtensionStateService()
    await store.select_participation(peer_id, name, "kotlin_apk", "0.1.0")
    await store.set_participation_enabled(peer_id, name, True)
    row = await store.get_participation(peer_id, name)
    assert row is not None and row.distribution == "kotlin_apk" and row.enabled

  try:
    asyncio.run(scenario())
  finally:
    asyncio.run(engine.dispose())


def test_install_reuses_identity_created_concurrently_by_another_peer(
  setup_domain_engine, monkeypatch
):
  name = f"inkcre/identity-{uuid.uuid4().hex}"
  web_peer, python_peer = uuid.uuid4(), uuid.uuid4()
  with sqlmodel.Session(setup_domain_engine) as session:
    session.add_all(
      [
        PeerModel(id=web_peer, name="web-peer"),
        PeerModel(id=python_peer, name="python-peer"),
      ]
    )
    session.commit()
  engine = create_async_engine(setup_domain_engine.url)
  sessions = async_sessionmaker(engine)
  core = Core(engine)

  async def scenario():
    store = ExtensionStateService()
    host = ExtensionHost(store=store)
    repository_url = "https://github.com/InKCre/impl-py"
    read_miss = asyncio.Event()
    get = ExtensionRepository.get

    async def observe_get(repository, extension_name, *, lock=False):
      row = await get(repository, extension_name, lock=lock)
      if extension_name == name and row is None:
        read_miss.set()
      return row

    monkeypatch.setattr(ExtensionRepository, "get", observe_get)

    async def prepare_python(pin, directory, *, restore):
      assert pin.source_repository == repository_url
      return SimpleNamespace(
        release=SimpleNamespace(nickname="Forge short name"), wheel=None
      )

    monkeypatch.setattr(host, "_prepare_python", prepare_python)

    async def select():
      return await host.select(
        name, "python", "1.2.3", peer_id=python_peer, source_repository=repository_url
      )

    async with sessions() as writer:
      async with writer.begin():
        writer.add(
          ExtensionModel(
            name=name,
            nickname="已登记的展示名",
            config={"language": "zh"},
            state={"cursor": 12},
          )
        )
        await writer.flush()
        writer.add(
          ExtensionPeerParticipationModel(
            name=name,
            peer_id=web_peer,
            distribution="module_federation",
            version="3.0.0",
            enabled=True,
          )
        )
        pending = asyncio.create_task(select())
        try:
          await asyncio.wait_for(read_miss.wait(), timeout=5)
        except BaseException:
          pending.cancel()
          await asyncio.gather(pending, return_exceptions=True)
          raise
    selected = await asyncio.wait_for(pending, timeout=5)
    installed = await host.get(name)
    assert (installed.nickname, installed.config, installed.state) == (
      "已登记的展示名",
      {"language": "zh"},
      {"cursor": 12},
    )

    assert await select() == selected
    assert await store.ensure(name, initial_nickname="another release") == installed
    assert await store.get(name) == installed
    assert (await store.list()).count(installed) == 1
    web = await store.get_participation(web_peer, name)
    python = await store.get_participation(python_peer, name)
    assert web is not None and (web.distribution, web.version, web.enabled) == (
      "module_federation",
      "3.0.0",
      True,
    )
    assert python is not None and (
      python.distribution,
      python.version,
      python.source_repository,
    ) == ("python", "1.2.3", repository_url)

    new_name = f"{name}-new"
    created = await store.ensure(new_name, initial_nickname="first release")
    assert (created.nickname, created.config, created.state) == ("first release", {}, {})

  try:
    with core.bind(), asyncio.Runner() as runner:
      runner.run(scenario())
  finally:
    asyncio.run(engine.dispose())


@pytest.mark.parametrize(
  ("version", "source_repository"),
  [("2.0.0", None), ("1.0.0", "https://github.com/InKCre/impl-py")],
)
def test_selection_change_clears_schema_and_rejects_late_old_callback(
  setup_domain_engine, version, source_repository
):
  peer_id = uuid.uuid4()
  name = f"inkcre/schema-{peer_id.hex}"
  with sqlmodel.Session(setup_domain_engine) as session:
    session.add(PeerModel(id=peer_id, name="schema-cas-test"))
    session.add(ExtensionModel(name=name))
    session.flush()
    session.add(
      ExtensionPeerParticipationModel(
        name=name,
        peer_id=peer_id,
        distribution="python",
        version="1.0.0",
        enabled=False,
        config_schema={"title": "old"},
      )
    )
    session.commit()

  engine = create_async_engine(setup_domain_engine.url)
  core = Core(engine)
  store = ExtensionStateService()

  async def scenario():
    old_selection = await store.get_participation(peer_id, name)
    assert old_selection is not None
    selected = await store.select_participation(
      peer_id, name, "python", version, source_repository=source_repository
    )
    assert selected.config_schema is None
    with setup_domain_engine.connect() as connection:
      assert connection.exec_driver_sql(
        "SELECT config_schema IS NULL "
        "FROM inkcre.extension_peer_participations "
        "WHERE name = %s AND peer_id = %s",
        (name, peer_id),
      ).scalar_one()
    with pytest.raises(ExtensionStateConflictError, match="selection changed"):
      await store.update_participation_config_schema(
        old_selection, {"title": "late old schema"}
      )
    current = await store.get_participation(peer_id, name)
    assert current is not None
    assert (
      current.distribution,
      current.version,
      current.source_repository,
      current.config_schema,
    ) == (
      "python",
      version,
      source_repository,
      None,
    )

  try:
    with core.bind(), asyncio.Runner() as runner:
      runner.run(scenario())
  finally:
    asyncio.run(engine.dispose())


def test_setup_source_and_cron_use_simple_core_owned_operations(
  setup_domain_engine, monkeypatch
):
  import asyncio
  from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
  from inkcre_core.persistence.cron import uow as cron_uow
  from inkcre_core.persistence.job import uow as job_uow
  from inkcre_core.persistence.source import uow as source_uow

  engine = create_async_engine(setup_domain_engine.url)
  factory = async_sessionmaker(engine, expire_on_commit=False)
  for module in (source_uow, job_uow, cron_uow):
    monkeypatch.setattr(module, "AsyncSessionFactory", factory)

  async def scenario():
    source_type = f"{BookmarkSource.__module__}.{BookmarkSource.__qualname__}"
    await SourceManager.sync_source_types_async({source_type: BookmarkSource})
    await JobManager.sync_job_types()
    source = await SourceManager.create(source_type, nickname="Twitter Bookmarks")
    assert source.id is not None
    form = CronForm(
      schedule="0 6 * * *",
      job_type=SOURCE_COLLECT_JOB_TYPE,
      job_parameters={"source": source.id, "config": {"full": False}},
    )
    cron = await CronManager.create(form)
    assert cron.id is not None
    first = await CronManager.run_now(cron.id)
    second = await CronManager.run_now(cron.id)
    assert second.id != first.id
    rebound = await CronManager.update(cron.id, form.model_copy(update={"enabled": False}))
    assert rebound.enabled is False

  try:
    with asyncio.Runner() as runner:
      runner.run(scenario())
  finally:
    asyncio.run(engine.dispose())
