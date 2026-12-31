"""Real PostgreSQL proof for Peer snapshots, database-time lease and discovery."""

from contextlib import contextmanager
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
from inkcre_core.schemas.peer import (
  PEER_HTTP_PROTOCOL,
  PeerCapabilityAdvertisement,
  PeerModel,
)
from tests.database import TestSession, isolated_extension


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
      with TestSession.begin() as db:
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
  with TestSession.begin() as db:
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
  assert await PeerManager.maintain_on_demand(90)
  renewed = await PeerManager.get_with_lease(local_peer.id)
  assert renewed and renewed["lease_active"]


async def test_periodic_peer_maintenance_reconciles_routes_and_renews_the_lease(local_peer):
  def edit_peer(**fields):
    with TestSession.begin() as db:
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

  # A custom protocol can distinguish a flag from a number even though True == 1.
  class Flag:
    capability = "flag"
    enabled: int | bool = 1

    def advertise(self, config):
      inbound = {"protocol": "custom", "parameters": {"enabled": self.enabled}}
      return PeerCapabilityAdvertisement.model_validate(
        {"id": self.capability, "inbound": inbound}
      )

  flag = Flag()
  PeerManager.register_inbound(flag)
  await PeerManager.maintain_self(90)
  flag.enabled = True
  (published,) = (await PeerManager.publish_self()).capability_snapshot()
  assert published.inbound.parameters["enabled"] is True


@contextmanager
def serving_peer(monkeypatch, peer_id):
  """Start the real ASGI lifespan, including discovery, and wait for publication."""
  from fastapi.testclient import TestClient

  import run
  from app.core import create_core
  from app.runtime import RuntimeStatus
  from inkcre_core.auth import create_peer_jwt

  service = create_core()
  service.options = replace(service.options, peer_id=peer_id)
  monkeypatch.setattr(run, "RUNTIME_STATUS", RuntimeStatus())
  monkeypatch.setattr(run.api_app, "middleware_stack", None)
  (binding,) = (m for m in run.api_app.user_middleware if m.kwargs.get("core") is run.CORE)
  monkeypatch.setitem(binding.kwargs, "core", service)

  with TestClient(run.api_app) as client:
    deadline = time.monotonic() + 10
    while (response := client.get("/readyz")).status_code != 200:
      runtime = response.json()["runtime"]
      assert runtime["phase"] != "failed" and time.monotonic() < deadline, runtime
      time.sleep(0.02)
    client.headers["Authorization"] = f"Bearer {create_peer_jwt(run.settings.jwt_secret)}"
    yield client


async def test_failed_cold_restore_preserves_intent_and_core_readiness(
  monkeypatch, empty_graph
):
  """An unavailable Extension remains visible while the Core serves requests."""
  import run
  from app.business.extension.state import ExtensionParticipation, ExtensionStateService
  from inkcre_core.schemas.extension import ExtensionModel

  monkeypatch.setattr(run, "SKIP_EXTENSION_START", False)
  peer = uuid.uuid4()
  name = f"issue121/missing-{peer.hex}"
  record = PeerModel(
    id=peer,
    name="failed-restore-test",
    config={"extension_registry_url": "http://127.0.0.1:1"},
  )
  with isolated_extension(name, record):
    store = ExtensionStateService()
    await store.select_participation(
      ExtensionParticipation(
        peer_id=peer, name=name, distribution="python", version="0.0.0", enabled=False
      ),
      "Failed restore test",
    )
    await store.set_participation_enabled(peer, name, True)
    with serving_peer(monkeypatch, peer) as client:
      status = client.post(
        "/extension-management/v2", json={"action": "status", "extension": name}
      )
      assert status.status_code == 200
      (extension_status,) = status.json()["extensions"]
      assert extension_status["enabled"]
      assert not extension_status["running"]
      assert extension_status["error"]
      with TestSession() as db:
        extension = db.get_one(ExtensionModel, name)
        assert extension.installations[str(peer)]["enabled"]
        assert db.get_one(PeerModel, peer).lease_expires_at is not None


async def test_disabling_lease_renewal_preserves_direct_http_and_job_timers(
  monkeypatch, seed_record, program_sessions, empty_graph
):
  import run
  from app.settings import get_settings

  monkeypatch.setenv("PEER_LEASE_RENEW_INTERVAL_SECONDS", "0")
  monkeypatch.setenv("PEER_LEASE_TTL_SECONDS", "1")
  monkeypatch.setattr(run, "settings", get_settings())
  peer = uuid.uuid4()
  seed_record(
    PeerModel(
      id=peer,
      name="retrieval-snapshot-test",
      config={"http_public_base_url": "https://peer.example/core/"},
    )
  )
  with serving_peer(monkeypatch, peer) as client:
    snapshot = client.get("/peers/self")
    assert snapshot.status_code == 200
    detail = snapshot.json()
    assert detail["config"]["http_public_base_url"] == "https://peer.example/core/"
    listed = client.get("/peers").json()["peers"]
    current = next(item for item in listed if item["id"] == detail["id"])
    assert "config" not in current and "config_schema" not in current
    assert current["capabilities"] == detail["capabilities"]
    ids = {cap["id"] for cap in detail["capabilities"]}
    assert ids.isdisjoint(
      {
        "core.retrieval_program.v2",
        "core.retrieval_program.v3",
        "core.feature_retrieval.lexical.v1",
        "core.feature_retrieval.lexical.targets.v1",
        "core.semantic_retrieval.v1",
      }
    )
    for capability, endpoint in (
      ("core.retrieval_program.v4", "programs"),
      ("core.feature_retrieval.v1", "features"),
    ):
      assert {
        "id": capability,
        "inbound": {
          "protocol": PEER_HTTP_PROTOCOL,
          "parameters": {
            "method": "POST",
            "url": f"https://peer.example/core/retrieval/{endpoint}",
          },
        },
      } in snapshot.json()["capabilities"]
    result = client.post("/retrieval/programs", json={"script": "42"})
    assert result.status_code == 200
    assert result.json()["value"] == 42
    program_sessions.add(uuid.UUID(result.json()["session"]))

    assert client.portal is not None
    job_ids = {job.id for job in client.portal.call(run.scheduler.get_jobs)}
    assert "peer.refresh_self" not in job_ids
    assert {"jobs.check", "jobs.check_abort_requests", "crons.check"} <= job_ids

    deadline = time.monotonic() + 5
    while True:
      response = client.get("/peers/self")
      assert response.status_code == 200
      registered = response.json()
      assert registered["id"] == str(peer)
      assert registered["lease_expires_at"] is not None
      if not registered["lease_active"]:
        break
      assert time.monotonic() < deadline, registered
      time.sleep(0.02)
    assert client.get("/readyz").status_code == 200
