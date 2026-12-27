"""Real PostgreSQL proof for Peer snapshots, database-time lease and discovery."""

from dataclasses import replace
import datetime
import time
import uuid

from fastapi import FastAPI
import pytest
import sqlalchemy
from sqlalchemy import exc

from app.business.extension import EXTENSION_MANAGEMENT_CAPABILITY as CAPABILITY
from app.business.peer.routes import peer_inbounds
from app.routes.extension import ROUTER
from app.version import APPLICATION_VERSION
from inkcre_core import Core, CoreOptions
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, PeerModel
from tests.database import TestSession


pytestmark = pytest.mark.database


@pytest.fixture
async def local_peer(application_core_scope):
  options = CoreOptions(application_version=APPLICATION_VERSION)
  core = Core(application_core_scope.engine, options=options)
  app = FastAPI()
  app.include_router(ROUTER, prefix="/tools")
  # Only the mounted, non-OpenAPI management endpoint should be advertised.
  (inbound,) = peer_inbounds(app.routes)
  with core.bind():
    PeerManager.setup_builtin_outbounds()
    PeerManager.register_inbound(inbound)
    peer = await PeerManager.register_self()
    try:
      yield peer
    finally:
      await core.aclose()
      with TestSession() as db, db.begin():
        db.delete(peer)


def advertisement(base: str):
  return {
    "id": CAPABILITY,
    "inbound": {
      "protocol": PEER_HTTP_PROTOCOL,
      "parameters": {"method": "POST", "url": f"{base}/tools/extension-management/v2"},
    },
  }


async def test_real_snapshot_database_lease_and_candidate_filtering(
  local_peer, seed_record
):
  assert local_peer.application_version == APPLICATION_VERSION
  with TestSession() as db, db.begin():
    peer = db.get_one(PeerModel, local_peer.id)
    peer.name = "Human name"
    peer.application_version = "0.0.0"
    peer.config = {"http_public_base_url": "https://local.example/root/"}
    now = (
      db.connection()
      .execute(sqlalchemy.select(sqlalchemy.func.statement_timestamp()))
      .scalar_one()
    )

  live = seed_record(
    PeerModel(
      id=uuid.uuid4(),
      name="live",
      capabilities=[advertisement("https://remote.example")],
      lease_expires_at=now + datetime.timedelta(minutes=1),
    )
  )
  expired = seed_record(
    PeerModel(
      id=uuid.uuid4(),
      name="expired",
      capabilities=live.capabilities,
      lease_expires_at=now - datetime.timedelta(seconds=1),
    )
  )
  seed_record(
    PeerModel(
      id=uuid.uuid4(),
      name="malformed",
      capabilities=[{"id": CAPABILITY}],
      lease_expires_at=live.lease_expires_at,
    )
  )

  for _ in range(2):
    registered = await PeerManager.register_self()
    assert registered.name == "Human name"
    assert registered.application_version == APPLICATION_VERSION
    assert registered.config == peer.config

  published = await PeerManager.publish_self()
  assert published.capabilities == [advertisement("https://local.example/root")]
  expiry = await PeerManager.renew_self_lease(45)
  with TestSession() as db:
    now = (
      db.connection()
      .execute(sqlalchemy.select(sqlalchemy.func.statement_timestamp()))
      .scalar_one()
    )
  assert 40 < (expiry - now).total_seconds() <= 45
  candidates = await PeerManager._candidates(CAPABILITY, None)
  assert [candidate.peer.id for candidate in candidates] == [live.id]
  assert (await PeerManager._candidates(CAPABILITY, live.id))[0].peer.id == live.id
  assert await PeerManager._candidates(CAPABILITY, expired.id) == ()
  await PeerManager.clear_self_lease()
  cleared = await PeerManager.get_async(local_peer.id)
  assert cleared and cleared.lease_expires_at is None


async def test_periodic_peer_maintenance_reconciles_routes_and_renews_the_lease(local_peer):
  def edit_peer(**fields):
    with TestSession() as db, db.begin():
      peer = db.get_one(PeerModel, local_peer.id)
      for key, value in fields.items():
        setattr(peer, key, value)

  def publication():
    with TestSession() as db:
      peer = db.get_one(PeerModel, local_peer.id)
      return peer.capabilities, peer.lease_expires_at

  edit_peer(config={"http_public_base_url": "https://initial.example"})
  await PeerManager.refresh_self(45)
  await PeerManager.maintain_self(45)
  updated = {"http_public_base_url": "https://updated.example/core/"}
  edit_peer(config=updated)
  await PeerManager.clear_self_lease()
  await PeerManager.maintain_self(45)
  routes, previous = publication()
  assert routes == [advertisement("https://updated.example/core")]
  await PeerManager.maintain_self(90)
  _, renewed = publication()
  assert previous and renewed and renewed > previous

  edit_peer(config={"http_public_base_url": "not-an-http-url"})
  with pytest.raises(ValueError, match="Current Peer config is invalid"):
    await PeerManager.maintain_self(90)
  assert publication() == (routes, renewed)

  # Repair an external overwrite even when the desired local routes did not change.
  edit_peer(config=updated, capabilities=[])
  await PeerManager.maintain_self(90)
  restored = publication()
  assert restored[0] == routes

  edit_peer(config={"http_public_base_url": "https://recovered.example"})
  with pytest.raises(exc.IntegrityError, match="peer lease TTL must be positive"):
    await PeerManager.maintain_self(0)
  assert publication() == restored
  await PeerManager.maintain_self(90)
  assert publication()[0] == [advertisement("https://recovered.example")]

  PeerManager.unregister_inbound(CAPABILITY)
  await PeerManager.maintain_self(90)
  peer = await PeerManager.get_with_lease(local_peer.id)
  assert peer and peer["lease_active"] and peer["capabilities"] == []


async def test_failed_cold_restore_preserves_intent_and_core_readiness(monkeypatch):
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
    await store.select_participation(
      ExtensionParticipation(
        peer_id=peer, name=name, distribution="python", version="0.0.0", enabled=False
      ),
      "Failed restore test",
    )
    await store.set_participation_enabled(peer, name, True)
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
      for version in ("v2", "v3"):
        assert {
          "id": f"core.retrieval_program.{version}",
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
