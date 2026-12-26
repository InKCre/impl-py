"""Real PostgreSQL proof for Peer snapshots, database-time lease and discovery."""

from dataclasses import replace
from inkcre_core import current_core
import datetime
import time
import uuid

import pytest
import sqlalchemy
from sqlalchemy import event, exc
from sqlmodel import col

from inkcre_core.business.peer import PeerHTTPInbound, PeerManager
from tests.database import TestSession
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, PeerModel
from app.version import APPLICATION_VERSION


pytestmark = pytest.mark.database

CAPABILITY = "core.peer.integration.v1"


def test_real_snapshot_database_lease_and_candidate_filtering(monkeypatch, async_runner):
  original_options = current_core().options
  original_inbounds = current_core().inbounds
  original_outbounds = current_core().outbounds
  local = uuid.uuid4()
  live = uuid.uuid4()
  expired = uuid.uuid4()
  malformed = uuid.uuid4()
  peer_ids = (local, live, expired, malformed)
  try:
    monkeypatch.setattr(current_core(), "inbounds", {})
    monkeypatch.setattr(current_core(), "outbounds", {})
    monkeypatch.setattr(
      current_core(),
      "options",
      replace(current_core().options, peer_id=local, peer_name="integration-local"),
    )

    async_runner.run(PeerManager.register_self())
    PeerManager.setup_builtin_outbounds()
    PeerManager.register_inbound(PeerHTTPInbound(CAPABILITY, "POST", "/integration-action"))
    with TestSession() as db:
      local_row = db.get(PeerModel, local)
      assert local_row is not None
      assert local_row.application_version == APPLICATION_VERSION
      local_row.name = "Human name"
      local_row.application_version = "0.0.0"
      local_row.config = {"http_public_base_url": "https://local.example/root/"}
      db.add(local_row)
      now = (
        db.connection()
        .execute(sqlalchemy.select(sqlalchemy.func.statement_timestamp()))
        .scalar_one()
      )
      advertisement = {
        "id": CAPABILITY,
        "inbound": {
          "protocol": PEER_HTTP_PROTOCOL,
          "parameters": {
            "method": "POST",
            "url": "https://remote.example/integration-action",
          },
        },
      }
      db.add(
        PeerModel(
          id=live,
          name="live",
          capabilities=[advertisement],
          lease_expires_at=now + datetime.timedelta(minutes=1),
        )
      )
      db.add(
        PeerModel(
          id=expired,
          name="expired",
          capabilities=[advertisement],
          lease_expires_at=now - datetime.timedelta(seconds=1),
        )
      )
      db.add(
        PeerModel(
          id=malformed,
          name="malformed",
          capabilities=[{"id": CAPABILITY}],
          lease_expires_at=now + datetime.timedelta(minutes=1),
        )
      )
      db.commit()

    registered_again = async_runner.run(PeerManager.register_self())
    assert registered_again.name == "Human name"
    assert registered_again.application_version == APPLICATION_VERSION

    version = (
      sqlalchemy.select(sqlalchemy.column("ctid"))
      .select_from(PeerModel)
      .where(col(PeerModel.id) == local)
    )
    with TestSession() as db:
      before = db.scalar(version)
      unchanged = async_runner.run(PeerManager.register_self())
      assert db.scalar(version) == before
      assert unchanged.name == "Human name"
      assert unchanged.config == registered_again.config

    published = async_runner.run(PeerManager.publish_self())
    assert published.capabilities == [
      {
        "id": CAPABILITY,
        "inbound": {
          "protocol": PEER_HTTP_PROTOCOL,
          "parameters": {
            "method": "POST",
            "url": "https://local.example/root/integration-action",
          },
        },
      }
    ]
    expiry = async_runner.run(PeerManager.renew_self_lease(45))
    with TestSession() as db:
      remaining = (
        db.connection()
        .execute(
          sqlalchemy.select(
            sqlalchemy.func.extract(
              "epoch",
              expiry - sqlalchemy.func.statement_timestamp(),
            )
          )
        )
        .scalar_one()
      )
    assert 40 < float(remaining) <= 45

    candidates = async_runner.run(PeerManager._candidates(CAPABILITY, None))
    assert [candidate.peer.id for candidate in candidates] == [live]
    assert async_runner.run(PeerManager._candidates(CAPABILITY, live))[0].peer.id == live
    assert async_runner.run(PeerManager._candidates(CAPABILITY, expired)) == ()

    async_runner.run(PeerManager.clear_self_lease())
    cleared = async_runner.run(PeerManager.get_async(local))
    assert cleared is not None
    assert cleared.lease_expires_at is None
  finally:
    monkeypatch.setattr(current_core(), "inbounds", original_inbounds)
    monkeypatch.setattr(current_core(), "outbounds", original_outbounds)
    monkeypatch.setattr(current_core(), "options", original_options)
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.peers WHERE id = ANY(:ids)"),
        {"ids": list(peer_ids)},
      )
      db.commit()


def test_periodic_peer_maintenance_reconciles_routes_and_renews_in_one_checkout(
  monkeypatch, async_runner
):
  core = current_core()
  local, observer = uuid.uuid4(), uuid.uuid4()
  monkeypatch.setattr(core, "options", replace(core.options, peer_id=local))
  monkeypatch.setattr(core, "inbounds", {})
  monkeypatch.setattr(core, "outbounds", {})
  PeerManager.setup_builtin_outbounds()
  PeerManager.register_inbound(PeerHTTPInbound(CAPABILITY, "POST", "/integration-action"))

  def edit_peer(**fields):
    with TestSession() as db:
      peer = db.get(PeerModel, local)
      assert peer is not None
      for name, value in fields.items():
        setattr(peer, name, value)
      db.commit()

  async def candidates():
    # Ask from a different Peer, as real discovery excludes the local instance.
    monkeypatch.setattr(core, "options", replace(core.options, peer_id=observer))
    try:
      return await PeerManager._candidates(CAPABILITY, local)
    finally:
      monkeypatch.setattr(core, "options", replace(core.options, peer_id=local))

  try:
    async_runner.run(PeerManager.register_self())
    edit_peer(config={"http_public_base_url": "https://initial.example"})
    async_runner.run(PeerManager.refresh_self(45))
    async_runner.run(PeerManager.maintain_self(45))

    edit_peer(config={"http_public_base_url": "https://updated.example/core/"})
    async_runner.run(PeerManager.clear_self_lease())
    assert async_runner.run(candidates()) == ()
    async_runner.run(PeerManager.maintain_self(45))
    (candidate,) = async_runner.run(candidates())
    assert candidate.advertisement.inbound.parameters["url"] == (
      "https://updated.example/core/integration-action"
    )
    previous_expiry = candidate.peer.lease_expires_at

    # An unchanged advertisement needs just the fingerprint and renewal queries.
    checkouts = []
    statements = []

    def record_checkout(*_):
      checkouts.append(1)

    def record_statement(_conn, _cursor, statement, *_):
      statements.append(statement)

    engine = core.engine.sync_engine
    event.listen(engine, "checkout", record_checkout)
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
      async_runner.run(PeerManager.maintain_self(90))
    finally:
      event.remove(engine, "checkout", record_checkout)
      event.remove(engine, "before_cursor_execute", record_statement)
    assert len(checkouts) == 1
    assert len(statements) == 2
    assert "sha256(" in statements[0] and "FOR UPDATE" in statements[0]
    assert "renew_peer_lease(" in statements[1]
    (candidate,) = async_runner.run(candidates())
    renewed_expiry = candidate.peer.lease_expires_at
    assert previous_expiry is not None and renewed_expiry is not None
    assert renewed_expiry > previous_expiry

    # Invalid external configuration still blocks both publication and renewal.
    edit_peer(config={"http_public_base_url": "not-an-http-url"})
    with pytest.raises(ValueError, match="Current Peer config is invalid"):
      async_runner.run(PeerManager.maintain_self(90))
    (candidate,) = async_runner.run(candidates())
    assert candidate.peer.lease_expires_at == renewed_expiry
    assert candidate.advertisement.inbound.parameters["url"] == (
      "https://updated.example/core/integration-action"
    )

    # An external edit to the snapshot is repaired even with unchanged local inputs.
    edit_peer(config={"http_public_base_url": "https://updated.example/core/"})
    edit_peer(capabilities=[])
    assert async_runner.run(candidates()) == ()
    async_runner.run(PeerManager.maintain_self(90))
    (candidate,) = async_runner.run(candidates())
    assert candidate.advertisement.inbound.parameters["url"] == (
      "https://updated.example/core/integration-action"
    )
    renewed_expiry = candidate.peer.lease_expires_at

    edit_peer(config={"http_public_base_url": "https://recovered.example"})
    with pytest.raises(exc.IntegrityError, match="peer lease TTL must be positive"):
      async_runner.run(PeerManager.maintain_self(0))
    (candidate,) = async_runner.run(candidates())
    assert candidate.peer.lease_expires_at == renewed_expiry
    assert candidate.advertisement.inbound.parameters["url"] == (
      "https://updated.example/core/integration-action"
    )
    async_runner.run(PeerManager.maintain_self(90))
    (candidate,) = async_runner.run(candidates())
    assert candidate.advertisement.inbound.parameters["url"] == (
      "https://recovered.example/integration-action"
    )

    PeerManager.unregister_inbound(CAPABILITY)
    async_runner.run(PeerManager.maintain_self(90))
    assert async_runner.run(candidates()) == ()
    peer = async_runner.run(PeerManager.get_with_lease(local))
    assert peer is not None and peer["lease_active"] and peer["capabilities"] == []
  finally:
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.peers WHERE id = :peer"), {"peer": local}
      )
      db.commit()


def test_failed_cold_restore_preserves_intent_and_core_readiness(monkeypatch, async_runner):
  """An unavailable Extension remains visible while the Core serves requests."""
  from fastapi.testclient import TestClient

  import run
  from inkcre_core.auth import create_peer_jwt
  from inkcre_core.schemas.extension import ExtensionModel

  from app.business.extension.state import ExtensionParticipation, ExtensionStateService
  from app.core import create_core

  peer = uuid.uuid4()
  name = f"issue121/missing-{peer.hex}"
  service_core = create_core()
  service_core.options = replace(service_core.options, peer_id=peer)
  original_core = run.CORE
  monkeypatch.setattr(run, "CORE", service_core)
  monkeypatch.setattr(run.api_app, "middleware_stack", None)
  for middleware in run.api_app.user_middleware:
    if middleware.kwargs.get("core") is original_core:
      monkeypatch.setitem(middleware.kwargs, "core", service_core)
  monkeypatch.setattr(run, "SKIP_EXTENSION_START", False)
  with TestSession() as db:
    db.add(
      PeerModel(
        id=peer,
        name="failed-restore-test",
        config={"extension_registry_url": "http://127.0.0.1:1"},
      )
    )
    db.commit()
  store = ExtensionStateService()
  try:
    async_runner.run(
      store.select_participation(
        ExtensionParticipation(
          peer_id=peer, name=name, distribution="python", version="0.0.0", enabled=False
        ),
        "Failed restore test",
      )
    )
    async_runner.run(store.set_participation_enabled(peer, name, True))
    with TestClient(run.api_app) as client:
      deadline = time.monotonic() + 10
      while True:
        response = client.get("/readyz")
        runtime = response.json()["runtime"]
        if response.status_code == 200:
          break
        assert runtime["phase"] != "failed", runtime
        assert time.monotonic() < deadline, runtime
        time.sleep(0.02)
      headers = {"Authorization": f"Bearer {create_peer_jwt(run.settings.jwt_secret)}"}
      status = client.post(
        "/extension-management/v2",
        headers=headers,
        json={"action": "status", "extension": name},
      )
      assert status.status_code == 200
      (extension_status,) = status.json()["extensions"]
      assert extension_status["enabled"]
      assert not extension_status["running"]
      assert extension_status["error"]
      with TestSession() as db:
        extension = db.get(ExtensionModel, name)
        assert extension is not None and extension.installations[str(peer)]["enabled"]
        registered = db.get(PeerModel, peer)
        assert registered is not None and registered.lease_expires_at is not None
  finally:
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.peers WHERE id = :peer"), {"peer": peer}
      )
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.extensions WHERE name = :name"),
        {"name": name},
      )
      db.commit()


def test_disabling_lease_renewal_preserves_direct_http_and_job_timers(monkeypatch):
  from fastapi.testclient import TestClient

  import run
  from app import scheduler as app_scheduler
  from app.core import create_core
  from app.settings import get_settings
  from inkcre_core.auth import create_peer_jwt

  monkeypatch.setenv("PEER_LEASE_RENEW_INTERVAL_SECONDS", "0")
  monkeypatch.setenv("PEER_LEASE_TTL_SECONDS", "1")
  settings = get_settings()
  monkeypatch.setattr(run, "settings", settings)
  peer = uuid.uuid4()
  service_core = create_core()
  service_core.options = replace(service_core.options, peer_id=peer)
  original_core = run.CORE
  monkeypatch.setattr(run, "CORE", service_core)
  monkeypatch.setattr(app_scheduler, "CORE", service_core)
  monkeypatch.setattr(run.api_app, "middleware_stack", None)
  for middleware in run.api_app.user_middleware:
    if middleware.kwargs.get("core") is original_core:
      monkeypatch.setitem(middleware.kwargs, "core", service_core)

  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  try:
    with TestSession() as db:
      db.add(
        PeerModel(
          id=peer,
          name="retrieval-snapshot-test",
          config={"http_public_base_url": "https://peer.example/core/"},
        )
      )
      db.commit()
    with TestClient(run.api_app) as client:
      deadline = time.monotonic() + 10
      while True:
        response = client.get("/readyz")
        if response.status_code == 200:
          break
        runtime = response.json()["runtime"]
        assert runtime["phase"] != "failed", runtime
        assert time.monotonic() < deadline, runtime
        time.sleep(0.02)

      snapshot = client.get("/peers/self", headers=headers)
      assert snapshot.status_code == 200
      assert {
        "id": "core.retrieval_program.v2",
        "inbound": {
          "protocol": PEER_HTTP_PROTOCOL,
          "parameters": {
            "method": "POST",
            "url": "https://peer.example/core/retrieval/programs",
          },
        },
      } in snapshot.json()["capabilities"]
      result = client.post(
        "/retrieval/programs",
        headers=headers,
        json={"script": "42"},
      )
      assert result.status_code == 200
      assert result.json()["value"] == 42
      assert result.json()["session"]

      assert client.portal is not None
      job_ids = {job.id for job in client.portal.call(run.scheduler.get_jobs)}
      assert "peer.refresh_self" not in job_ids
      assert {"jobs.check", "jobs.check_abort_requests", "crons.check"} <= job_ids

      deadline = time.monotonic() + 5
      while True:
        response = client.get("/peers/self", headers=headers)
        assert response.status_code == 200
        registered = response.json()
        assert registered["id"] == str(peer)
        assert registered["lease_expires_at"] is not None
        if not registered["lease_active"]:
          break
        assert time.monotonic() < deadline, registered
        time.sleep(0.02)
      assert client.get("/readyz").status_code == 200
  finally:
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.peers WHERE id = :peer"), {"peer": peer}
      )
      db.commit()
