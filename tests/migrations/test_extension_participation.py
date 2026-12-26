"""Extension upgrades and per-Peer installation choices on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import os
import uuid

from alembic import command
import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
import pytest

from app.business.extension.errors import ExtensionStateConflictError
from app.business.extension.main import ExtensionHost
from app.business.extension.state import ExtensionParticipation, ExtensionStateService
from app.database_contract.connection import psycopg_database_url
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.extension.main import SelectExtensionCommand
from inkcre_core.schemas.peer import PeerModel
from scripts.automation.production_preflight import collect_database_inventory
from tests.database import TestSession


pytestmark = pytest.mark.database


def _read_preflight_inventory(url: str, peer: uuid.UUID) -> dict:
  settings = []

  class SnapshotCursor(psycopg.Cursor):
    def execute(self, query, params=None, *, prepare=None, binary=None):
      statement = query.lstrip().upper()
      assert statement.startswith(("SET TRANSACTION", "SELECT")), statement
      if not settings and statement.startswith("SELECT"):
        with psycopg.Cursor(self.connection) as inspection:
          settings.append(
            inspection.execute(
              "SELECT current_setting('transaction_read_only'), "
              "current_setting('transaction_isolation')"
            ).fetchone()
          )
      return super().execute(query, params, prepare=prepare, binary=binary)

  with psycopg.connect(url, autocommit=True, cursor_factory=SnapshotCursor) as connection:
    inventory = collect_database_inventory(connection, peer)
  assert settings == [("on", "repeatable read")]
  return inventory


def test_upgrade_preserves_shared_state_and_exact_unresolved_legacy_pin(
  historical_database,
):
  config, database_url = historical_database
  url = psycopg_database_url(database_url)
  command.upgrade(config, "3d9593b0c855")
  peer = uuid.uuid4()
  with psycopg.connect(url) as connection:
    connection.execute(
      "INSERT INTO inkcre.peers (id, name, config_schema) "
      "VALUES (%s, 'legacy-peer', '{}'::jsonb)",
      (peer,),
    )
    connection.execute(
      "INSERT INTO inkcre.extensions (name, version, enabled, config_schema, config) "
      "VALUES ('inkcre/legacy', '0.7.4', '{}'::uuid[], "
      """'{"type":"object"}'::jsonb, '{"shared":true}'::jsonb)"""
    )
    connection.execute(
      "UPDATE inkcre.extensions SET enabled = ARRAY[%s]::uuid[] "
      "WHERE name = 'inkcre/legacy'",
      (peer,),
    )
    connection.execute(
      """UPDATE inkcre.extensions SET state = '{"progress":4}'::jsonb """
      "WHERE name = 'inkcre/legacy'"
    )
    connection.execute(
      "INSERT INTO inkcre.extensions (name, version, enabled) "
      "VALUES ('inkcre/disabled', '0.2.0', '{}'::uuid[])"
    )

  before = _read_preflight_inventory(url, peer)
  assert before["extension_selection_source"] == "legacy_extension_snapshot"
  assert before["extension_selections"] == [
    {
      "name": "inkcre/legacy",
      "peer_id": str(peer),
      "version": "0.7.4",
      "distribution": None,
      "enabled": True,
      "source_repository": None,
    }
  ]

  command.upgrade(config, "head")

  after = _read_preflight_inventory(url, peer)
  assert after["extension_selection_source"] == "extension_installations"
  assert after["extension_selections"] == before["extension_selections"]

  with psycopg.connect(url, autocommit=True) as connection:
    assert connection.execute(
      "SELECT installations -> %s FROM inkcre.extensions WHERE name = 'inkcre/legacy'",
      (str(peer),),
    ).fetchone() == (
      {
        "distribution": None,
        "version": "0.7.4",
        "enabled": True,
        "config_schema": None,
        "source_repository": None,
      },
    )
    assert connection.execute(
      "SELECT to_regclass('inkcre.extension_peer_participations')"
    ).fetchone() == (None,)
    assert connection.execute(
      "SELECT version, enabled, config_schema "
      "FROM inkcre_internal.extension_legacy_snapshots WHERE name = 'inkcre/legacy'"
    ).fetchone() == ("0.7.4", [peer], {"type": "object"})
    assert connection.execute(
      "SELECT config, state FROM inkcre.extensions WHERE name = 'inkcre/legacy'"
    ).fetchone() == ({"shared": True}, {"progress": 4})
    assert connection.execute(
      "SELECT installations FROM inkcre.extensions WHERE name = 'inkcre/disabled'"
    ).fetchone() == ({},)
    with pytest.raises(
      psycopg.errors.CheckViolation, match="invalid Extension installation"
    ):
      connection.execute(
        "SELECT inkcre.patch_extension_installation('inkcre/legacy', %s, "
        """'{"config_schema":{"type":"object"}}'::jsonb, '{}'::jsonb)""",
        (peer,),
      )


@pytest.fixture
def extension_identity():
  peer = uuid.uuid4()
  name = f"inkcre/test-{peer.hex}"
  with TestSession() as session:
    session.add(PeerModel(id=peer, name="participation-test"))
    session.add(ExtensionModel(name=name, config={"shared": True}))
    session.commit()
  try:
    yield peer, name
  finally:
    with TestSession() as session:
      row = session.get(PeerModel, peer)
      if row is not None:
        session.delete(row)
        session.flush()
      extension = session.get(ExtensionModel, name)
      if extension is not None:
        extension.state = {}
        session.flush()
        session.delete(extension)
      session.commit()


@pytest.fixture
def legacy_selection(extension_identity):
  peer, name = extension_identity
  with psycopg.connect(
    psycopg_database_url(os.environ["MIGRATION_DATABASE_URL"])
  ) as connection:
    connection.execute(
      "UPDATE inkcre.extensions SET installations = %s WHERE name = %s",
      (
        Jsonb(
          {
            str(peer): {
              "distribution": None,
              "version": "0.7.4",
              "enabled": True,
              "config_schema": None,
              "source_repository": None,
            }
          }
        ),
        name,
      ),
    )

  return peer, name


async def test_disable_unresolved_extension_without_installing_it(legacy_selection):
  peer, name = legacy_selection

  host = ExtensionHost()
  stopped = await host.disable(name, peer_id=peer)
  assert not stopped.enabled and stopped.identity == (None, "0.7.4", None)
  assert await host.disable(name, peer_id=peer) == stopped
  with pytest.raises(ExtensionStateConflictError, match="unresolved"):
    await host.store.set_participation_enabled(peer, name, True)
  with pytest.raises(ExtensionStateConflictError, match="legacy selection changed"):
    await host.store.resolve_legacy_python_participation(peer, name, "0.7.4")
  await host.unselect(name, peer_id=peer)
  assert await host.store.get_participation(peer, name) is None


async def test_enabled_legacy_resolution_preserves_exact_pin_and_null_schema(
  legacy_selection,
  monkeypatch,
  application_core_scope,
):
  from unittest.mock import ANY, AsyncMock, Mock
  from fastapi import FastAPI
  from app.business.extension import main as extensions
  from tests.extension_releases import ReleaseReader, acquired_distribution, release

  peer, name = legacy_selection

  store = ExtensionStateService()
  with pytest.raises(ExtensionStateConflictError, match="legacy selection changed"):
    await store.resolve_legacy_python_participation(peer, name, "0.7.3")
  descriptor = release(name, "0.7.4")
  registry = ReleaseReader(descriptor)
  host = ExtensionHost(store=store, release_client=registry, distribution_consumer=Mock())
  acquired = acquired_distribution(descriptor)
  monkeypatch.setattr(application_core_scope, "admit", None)
  monkeypatch.setattr(extensions.PeerManager, "get_current_peer_ref", lambda: peer)
  monkeypatch.setattr(extensions.AcquiredDistribution, "discover", lambda *_: acquired)
  start = AsyncMock(return_value=Mock())
  monkeypatch.setattr(host, "_start_acquired", start)
  await host.start_enabled(FastAPI())
  assert registry.lookups == [(name, "0.7.4")]
  resolved = await store.get_participation(peer, name)
  assert resolved and resolved.enabled and resolved.identity == ("python", "0.7.4", None)
  start.assert_awaited_once_with(ANY, ANY, resolved, descriptor.python, acquired)
  with pytest.raises(ExtensionStateConflictError, match="Cannot change"):
    await store.select_participation(
      resolved.model_copy(update={"distribution": "module_federation"}), "Test"
    )
  with TestSession() as session:
    extension = session.get(ExtensionModel, name)
    assert extension is not None and extension.config == {"shared": True}
    assert extension.installations[str(peer)] == {
      "distribution": "python",
      "version": "0.7.4",
      "enabled": True,
      "config_schema": None,
      "source_repository": None,
    }


async def test_peer_roles_enforce_shared_extension_identity_and_state(extension_identity):
  peer, name = extension_identity
  owner_url = psycopg_database_url(os.environ["MIGRATION_DATABASE_URL"])
  with psycopg.connect(owner_url, autocommit=True) as connection:
    connection.execute("SET ROLE authenticated")
    connection.execute(
      "SELECT inkcre.patch_extension_installation(%s, %s, "
      """'{"distribution":"python","version":"1.2.3","enabled":false}'::jsonb)""",
      (name, peer),
    )
    connection.execute(
      """UPDATE inkcre.extensions SET state = '{"shared":true}'::jsonb WHERE name = %s""",
      (name,),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
      connection.execute(
        "UPDATE inkcre.extensions SET state = '[]'::jsonb WHERE name = %s", (name,)
      )
    for role in ("authenticated", "inkcre_core"):
      connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
      with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute(
          "UPDATE inkcre.extensions SET name = 'inkcre/renamed' WHERE name = %s", (name,)
        )
      with pytest.raises(psycopg.errors.UndefinedColumn, match="version"):
        connection.execute(
          "UPDATE inkcre.extensions SET version = '2.0.0' WHERE name = %s", (name,)
        )
      with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute(
          "UPDATE inkcre.extensions SET installations = '{}' WHERE name = %s", (name,)
        )
    assert connection.execute(
      """UPDATE inkcre.extensions SET state = state || '{"core":true}'::jsonb """
      "WHERE name = %s RETURNING state",
      (name,),
    ).fetchone() == ({"shared": True, "core": True},)
    assert connection.execute(
      "SELECT installations -> %s ->> 'version' FROM inkcre.extensions WHERE name = %s",
      (str(peer), name),
    ).fetchone() == ("1.2.3",)

    connection.execute("SET ROLE anonymous")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
      connection.execute(
        "UPDATE inkcre.extensions SET state = '{}' WHERE name = %s", (name,)
      )

  store = ExtensionStateService()
  original_state = {"shared": True, "core": True}
  assert await store.read_state(name) == original_state
  await store.mutate_state(name, lambda state: {**state, "native": True})
  await store.remove_participation(peer, name)
  with pytest.raises(ExtensionStateConflictError, match="state is not empty"):
    await store.uninstall(name)
  assert await store.read_state(name) == {**original_state, "native": True}


async def test_peer_can_persist_its_own_distribution_format(extension_identity):
  peer, name = extension_identity
  selection = SelectExtensionCommand.model_validate(
    {
      "action": "select",
      "extension": name,
      "distribution": "kotlin_apk",
      "version": "0.1.0",
    }
  )
  store = ExtensionStateService()
  await store.select_participation(
    ExtensionParticipation(
      peer_id=peer,
      name=selection.extension,
      distribution=selection.distribution,
      version=selection.version,
      enabled=False,
    ),
    "Test",
  )
  await store.set_participation_enabled(peer, name, True)
  row = await store.get_participation(peer, name)
  assert row is not None and row.distribution == "kotlin_apk" and row.enabled


def test_single_table_cutover_keeps_versions_and_independent_writes(historical_database):
  config, database_url = historical_database
  url = psycopg_database_url(database_url)
  command.upgrade(config, "6fa473d9fc44")
  peer_a, peer_b = uuid.uuid4(), uuid.uuid4()
  name = "inkcre/mail"
  source = "https://github.com/InKCre/impl-py"
  with psycopg.connect(url) as connection:
    for peer in (peer_a, peer_b):
      connection.execute(
        "INSERT INTO inkcre.peers (id, name, config_schema) VALUES (%s, 'Mail', '{}')",
        (peer,),
      )
    connection.execute(
      "INSERT INTO inkcre.extensions (name, config) VALUES (%s, %s)",
      (name, Jsonb({"account": "shared"})),
    )
    connection.execute(
      "UPDATE inkcre.extensions SET state = %s WHERE name = %s",
      (Jsonb({"cursor": 1}), name),
    )
    for peer, version, repository in ((peer_a, "0.3.3", source), (peer_b, "0.3.2", None)):
      connection.execute(
        "INSERT INTO inkcre.extension_peer_participations "
        "(name, peer_id, distribution, version, enabled, source_repository) "
        "VALUES (%s, %s, 'python', %s, true, %s)",
        (name, peer, version, repository),
      )

  command.upgrade(config, "ab95bd82a1c4")

  def patch_choice(peer, patch, expected):
    with psycopg.connect(url) as connection:
      row = connection.execute(
        "SELECT inkcre.patch_extension_installation(%s, %s, %s, %s)",
        (name, peer, Jsonb(patch), Jsonb(expected)),
      ).fetchone()
      assert row is not None
      return row[0]

  with ThreadPoolExecutor(max_workers=2) as executor:
    upgraded = executor.submit(
      patch_choice, peer_a, {"version": "0.3.4"}, {"version": "0.3.3"}
    )
    disabled = executor.submit(
      patch_choice, peer_b, {"enabled": False}, {"version": "0.3.2"}
    )
    assert upgraded.result()["source_repository"] == source
    assert disabled.result()["version"] == "0.3.2"
  assert patch_choice(peer_a, {"version": "0.3.5"}, {"version": "0.3.3"}) is None

  with psycopg.connect(url) as connection:
    row = connection.execute(
      "SELECT config, state, installations FROM inkcre.extensions WHERE name = %s", (name,)
    ).fetchone()
  assert row is not None
  settings, state, installations = row
  assert settings == {"account": "shared"} and state == {"cursor": 1}
  assert installations[str(peer_a)]["version"] == "0.3.4"
  assert installations[str(peer_a)]["enabled"] is True
  assert installations[str(peer_b)]["version"] == "0.3.2"
  assert installations[str(peer_b)]["enabled"] is False

  command.downgrade(config, "6fa473d9fc44")
  with psycopg.connect(url) as connection:
    assert connection.execute(
      "SELECT version, enabled FROM inkcre.extension_peer_participations "
      "WHERE name = %s ORDER BY version",
      (name,),
    ).fetchall() == [("0.3.2", False), ("0.3.4", True)]


async def test_selection_change_clears_schema_and_rejects_late_old_callback(
  extension_identity,
):
  peer, name = extension_identity

  store = ExtensionStateService()
  old = await store.select_participation(
    ExtensionParticipation(
      peer_id=peer, name=name, distribution="python", version="1.0.0", enabled=False
    ),
    "Test",
  )
  await store.update_participation_config_schema(old, {"title": "old"})
  await store.select_participation(old.model_copy(update={"version": "2.0.0"}), "Test")
  with pytest.raises(ExtensionStateConflictError, match="selection changed"):
    await store.update_participation_config_schema(old, {"title": "late old schema"})
  row = await store.get_participation(peer, name)
  assert row is not None
  assert (row.distribution, row.version, row.config_schema) == ("python", "2.0.0", None)
