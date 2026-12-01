"""Historical Extension upgrade and current Peer participation on disposable PostgreSQL."""

import os
import uuid

from alembic import command
import jsonschema  # pyrefly: ignore[untyped-import]
import psycopg
from psycopg import sql
import pytest

from app.business.extension import main as extension_main
from app.business.extension.distribution import PipDistributionConsumer
from app.business.extension.errors import ExtensionStateConflictError
from app.business.extension.main import ExtensionHost
from app.business.extension.state import ExtensionStateService
from app.database_contract.connection import psycopg_database_url
from inkcre_core.schemas.extension import ExtensionModel, ExtensionPeerParticipationModel
from inkcre_core.schemas.extension.main import SelectExtensionCommand
from inkcre_core.schemas.peer import PeerModel
from scripts.automation.production_preflight import collect_database_inventory
from tests.database import TestSession
from tests.test_extension_startup_provision import (
  acquired_distribution,
  release,
  ReleaseReader,
)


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
    }
  ]

  command.upgrade(config, "head")

  after = _read_preflight_inventory(url, peer)
  assert after["extension_selection_source"] == "peer_participations"
  assert after["extension_selections"] == before["extension_selections"]

  with psycopg.connect(url, autocommit=True) as connection:
    assert connection.execute(
      "SELECT distribution, version, enabled, config_schema "
      "FROM inkcre.extension_peer_participations "
      "WHERE name = 'inkcre/legacy' AND peer_id = %s",
      (peer,),
    ).fetchone() == (None, "0.7.4", True, None)
    assert connection.execute(
      "SELECT version, enabled, config_schema "
      "FROM inkcre_internal.extension_legacy_snapshots WHERE name = 'inkcre/legacy'"
    ).fetchone() == ("0.7.4", [peer], {"type": "object"})
    assert connection.execute(
      "SELECT config, state FROM inkcre.extensions WHERE name = 'inkcre/legacy'"
    ).fetchone() == ({"shared": True}, {"progress": 4})
    assert (
      connection.execute(
        "SELECT 1 FROM inkcre.extension_peer_participations WHERE name = 'inkcre/disabled'"
      ).fetchone()
      is None
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="unresolved_schema_null"):
      connection.execute(
        "UPDATE inkcre.extension_peer_participations "
        """SET config_schema = '{"type":"object"}'::jsonb """
        "WHERE name = 'inkcre/legacy' AND peer_id = %s",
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
      extension = session.get(ExtensionModel, name)
      if extension is not None:
        extension.state = {}
        session.flush()
        session.delete(extension)
      row = session.get(PeerModel, peer)
      if row is not None:
        session.delete(row)
      session.commit()


def test_enabled_legacy_resolution_preserves_exact_pin_and_null_schema(
  extension_identity, async_runner
):
  peer, name = extension_identity
  with TestSession() as session:
    session.add(
      ExtensionPeerParticipationModel(
        name=name, peer_id=peer, distribution=None, version="0.7.4", enabled=True
      )
    )
    session.commit()

  async def scenario():
    store = ExtensionStateService()
    with pytest.raises(ExtensionStateConflictError, match="legacy selection changed"):
      await store.resolve_legacy_python_participation(peer, name, "0.7.3")
    await store.resolve_legacy_python_participation(peer, name, "0.7.4")
    with pytest.raises(ExtensionStateConflictError, match="Cannot change"):
      await store.select_participation(peer, name, "module_federation", "0.7.4")

  async_runner.run(scenario())
  with TestSession() as session:
    row = session.get(ExtensionPeerParticipationModel, (name, peer))
    assert row is not None
    assert (row.distribution, row.version, row.enabled, row.config_schema) == (
      "python",
      "0.7.4",
      True,
      None,
    )
    extension = session.get(ExtensionModel, name)
    assert extension is not None and extension.config == {"shared": True}


def test_peer_roles_enforce_shared_extension_identity_and_state(
  extension_identity, async_runner
):
  peer, name = extension_identity
  owner_url = psycopg_database_url(os.environ["MIGRATION_DATABASE_URL"])
  with psycopg.connect(owner_url, autocommit=True) as connection:
    connection.execute("SET ROLE authenticated")
    connection.execute(
      "INSERT INTO inkcre.extension_peer_participations "
      "(name, peer_id, distribution, version, enabled) "
      "VALUES (%s, %s, 'python', '1.2.3', false)",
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
    assert connection.execute(
      """UPDATE inkcre.extensions SET state = state || '{"core":true}'::jsonb """
      "WHERE name = %s RETURNING state",
      (name,),
    ).fetchone() == ({"shared": True, "core": True},)
    assert connection.execute(
      "SELECT version FROM inkcre.extension_peer_participations WHERE name = %s",
      (name,),
    ).fetchone() == ("1.2.3",)

    connection.execute("SET ROLE anonymous")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
      connection.execute(
        "UPDATE inkcre.extensions SET state = '{}' WHERE name = %s", (name,)
      )

  store = ExtensionStateService()
  original_state = {"shared": True, "core": True}
  assert async_runner.run(store.read_state(name)) == original_state
  async_runner.run(store.mutate_state(name, lambda state: {**state, "native": True}))
  async_runner.run(store.remove_participation(peer, name))
  with pytest.raises(ExtensionStateConflictError, match="state is not empty"):
    async_runner.run(store.uninstall(name))
  assert async_runner.run(store.read_state(name)) == {**original_state, "native": True}


def test_peer_can_persist_its_own_distribution_format(extension_identity, async_runner):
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
  async_runner.run(
    store.select_participation(
      peer, selection.extension, selection.distribution, selection.version
    )
  )
  async_runner.run(store.set_participation_enabled(peer, name, True))
  row = async_runner.run(store.get_participation(peer, name))
  assert row is not None and row.distribution == "kotlin_apk" and row.enabled


@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
def test_host_reselects_exact_distribution_with_existing_schema(
  extension_identity, async_runner, monkeypatch, enabled
):
  peer, name = extension_identity
  version = "1.0.0"
  schema = {"type": "object", "required": ["shared"]}
  descriptor = release(name, version)
  installed = acquired_distribution(descriptor)
  reader = ReleaseReader({(name, version): descriptor})
  host = ExtensionHost(
    release_client=reader,
    distribution_consumer=PipDistributionConsumer("https://registry.example"),
  )

  def discover(extension_name, extension_version, _core_version):
    assert (extension_name, extension_version) == (name, version)
    return installed

  monkeypatch.setattr(extension_main.AcquiredDistribution, "discover", discover)

  async def scenario():
    store = host.store
    await store.select_participation(peer, name, "python", version)
    await store.set_participation_enabled(peer, name, enabled)
    await store.update_participation_config_schema(peer, name, "python", version, schema)

    selected = await host.select(name, "python", version, peer_id=peer)
    assert selected.enabled is enabled
    assert selected.config_schema == schema
    assert reader.lookups == [(name, version)]
    if not enabled:
      with pytest.raises(
        jsonschema.ValidationError, match="'shared' is a required property"
      ):
        await host.update_config(name, {}, peer_id=peer)
    assert (await host.get(name)).config == {"shared": True}

  async_runner.run(scenario())
  with TestSession() as session:
    row = session.get(ExtensionPeerParticipationModel, (name, peer))
    assert row is not None
    assert row.config_schema == schema


@pytest.mark.parametrize(
  ("old_distribution", "old_version"),
  [("python", "1.0.0"), ("module_federation", "2.0.0"), (None, "2.0.0")],
  ids=["version", "distribution", "legacy"],
)
def test_selection_change_clears_schema_and_rejects_late_old_callback(
  extension_identity, async_runner, old_distribution, old_version
):
  peer, name = extension_identity
  with TestSession() as session:
    session.add(
      ExtensionPeerParticipationModel(
        name=name,
        peer_id=peer,
        distribution=old_distribution,
        version=old_version,
        enabled=False,
        config_schema={"title": "old"} if old_distribution is not None else None,
      )
    )
    session.commit()

  async def scenario():
    store = ExtensionStateService()
    await store.select_participation(peer, name, "python", "2.0.0")
    if old_distribution is not None:
      with pytest.raises(ExtensionStateConflictError, match="selection changed"):
        await store.update_participation_config_schema(
          peer, name, old_distribution, old_version, {"title": "late old schema"}
        )

  async_runner.run(scenario())
  with TestSession() as session:
    row = session.get(ExtensionPeerParticipationModel, (name, peer))
    assert row is not None
    assert (row.distribution, row.version, row.config_schema) == ("python", "2.0.0", None)
