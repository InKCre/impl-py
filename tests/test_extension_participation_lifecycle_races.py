"""A persisted intent change during startup withdraws the real Extension endpoint."""

import asyncio
from dataclasses import replace
import uuid

import fastapi
import httpx
import pydantic
import pytest
from sqlalchemy.exc import IntegrityError

from app.business.extension import main as extension_main
from app.business.extension.distribution import PipDistributionConsumer
from app.business.extension.errors import ExtensionStateConflictError
from app.business.extension.main import ExtensionBase, ExtensionHost
from app.business.extension.state import ExtensionParticipation, ExtensionStateService
from app.business.peer.routes import peer_capability
from app.core import CoreMiddleware
from app.settings import settings
from inkcre_core import Core, current_core
from inkcre_core.business.peer import PeerHTTPInbound, PeerManager
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.peer import PeerModel
from tests.database import TestSession
from tests.test_extension_startup_provision import (
  acquired_distribution,
  release,
  ReleaseReader,
)


@pytest.mark.database
def test_failed_first_selection_does_not_publish_a_shared_extension(
  async_runner, monkeypatch
):
  missing_peer = uuid.uuid4()
  name, version = f"inkcre/missing-{missing_peer.hex}", "1.2.3"
  candidate = release(name, version)
  acquired = acquired_distribution(candidate)
  monkeypatch.setattr(extension_main.AcquiredDistribution, "discover", lambda *_: acquired)
  host = ExtensionHost(
    release_client=ReleaseReader({(name, version): candidate}),
    distribution_consumer=PipDistributionConsumer("https://registry.example"),
  )
  with pytest.raises(IntegrityError):
    async_runner.run(host.select(name, "python", version, peer_id=missing_peer))
  assert async_runner.run(host.store.get(name)) is None


@pytest.mark.database
def test_concurrent_peer_selections_preserve_each_others_installation(
  async_runner, sql_reads
):
  python_peer, native_peer = uuid.uuid4(), uuid.uuid4()
  name = f"inkcre/concurrent-{python_peer.hex}"
  source = "https://github.com/InKCre/impl-py"
  store = ExtensionStateService()

  async def scenario():
    nickname = "Concurrent selections test"
    python, native = await asyncio.gather(
      store.select_participation(
        ExtensionParticipation(
          peer_id=python_peer,
          name=name,
          distribution="python",
          version="1.2.3",
          enabled=False,
          source_repository=source,
        ),
        nickname,
      ),
      store.select_participation(
        ExtensionParticipation(
          peer_id=native_peer,
          name=name,
          distribution="kotlin_apk",
          version="4.5.6",
          enabled=False,
        ),
        nickname,
      ),
    )
    assert await store.list_participations(python_peer) == (python,)
    assert await store.list_participations(native_peer) == (native,)
    assert python.source_repository == source
    assert native.source_repository is None

    # Distinct hosts have different process locks but share this config row.
    await asyncio.gather(
      ExtensionHost().patch_config(name, {"x": 1}, peer_id=python_peer),
      ExtensionHost().patch_config(name, {"y": 2}, peer_id=native_peer),
    )
    assert (await ExtensionHost().get(name)).config == {"x": 1, "y": 2}

    enabled, configured = await asyncio.gather(
      store.set_participation_enabled(python_peer, name, True),
      store.update_participation_config_schema(native, {"type": "object"}),
    )
    assert enabled.enabled and enabled.source_repository == source
    assert configured.config_schema == {"type": "object"}
    with pytest.raises(ExtensionStateConflictError, match="Cannot change"):
      await store.select_participation(
        python.model_copy(update={"source_repository": None}), "rejected"
      )
    assert (await ExtensionHost().get(name)).nickname == nickname
    host = ExtensionHost()
    sql_reads.clear()
    snapshot = await host.status(native_peer)
    installed = next(row for row in snapshot.extensions if row.name == name)
    assert installed.version == native.version
    assert installed.config_schema == configured.config_schema
    assert len(sql_reads) == 1
    assert (
      "extensions.config" not in sql_reads[0] and "extensions.state" not in sql_reads[0]
    )

    await store.remove_participation(native_peer, name)
    sql_reads.clear()
    (unselected,) = (await host.status(native_peer, name)).extensions
    assert unselected.version is None and not unselected.enabled
    assert len(sql_reads) == 1
    assert await store.list_participations(native_peer) == ()
    assert await store.list_participations(python_peer) == (enabled,)

  with TestSession() as session:
    for peer in (python_peer, native_peer):
      session.add(PeerModel(id=peer, name="concurrent-selection-test"))
    session.commit()
  try:
    async_runner.run(scenario())
  finally:
    with TestSession() as session:
      for peer in (python_peer, native_peer):
        row = session.get(PeerModel, peer)
        if row is not None:
          session.delete(row)
      session.flush()
      extension = session.get(ExtensionModel, name)
      if extension is not None:
        session.delete(extension)
      session.commit()


@pytest.mark.database
@pytest.mark.parametrize("startup_restore", [False, True], ids=["enable", "restore"])
def test_late_startup_candidate_is_discarded_after_intent_is_disabled(
  async_runner, monkeypatch, startup_restore: bool
):
  peer = uuid.uuid4()
  extension_id = f"race{peer.hex}"
  name = f"inkcre/{extension_id}"
  probe = f"/{extension_id}/probe"
  version = "1.2.3"
  candidate_release = release(name, version)
  acquired = acquired_distribution(candidate_release)
  host = ExtensionHost(
    release_client=ReleaseReader({(name, version): candidate_release}),
    distribution_consumer=PipDistributionConsumer("https://registry.example"),
  )
  store = ExtensionStateService()
  core = Core(settings.database_url, options=replace(current_core().options, peer_id=peer))
  app = fastapi.FastAPI()
  app.add_middleware(CoreMiddleware, core=core)

  async def scenario():
    published, finish_startup = asyncio.Event(), asyncio.Event()
    announcements = []
    inbound = PeerHTTPInbound("race.probe", "GET", probe)

    async def refresh(_ttl):
      announcements.append(core.inbounds.get(inbound.capability))

    monkeypatch.setattr(PeerManager, "refresh_self", refresh)

    class Config(pydantic.BaseModel):
      left: int = 0
      right: int = 0

    class Candidate(ExtensionBase[Config], ext_id=extension_id, config_cls=Config):
      @classmethod
      async def update_config_async(cls, value):
        raise AssertionError("Generic config writes must not invoke an Extension command")

      @classmethod
      def api_dependencies(cls) -> list:
        return []

      @classmethod
      def _register_apis(cls, router: fastapi.APIRouter) -> None:
        @router.get("/probe")
        @peer_capability("race.probe")
        async def get_probe() -> dict[str, bool]:
          return {"ready": True}

      @classmethod
      async def on_start_async(cls, app) -> None:
        await super().on_start_async(app)
        published.set()
        await finish_startup.wait()

    class LocalDistributionModules:
      def __init__(self, installed) -> None:
        assert installed is acquired

      def load(self, _base):
        return Candidate

      def assert_origins(self) -> None:
        pass

    monkeypatch.setattr(
      extension_main.AcquiredDistribution, "discover", lambda *_: acquired
    )
    monkeypatch.setattr(extension_main, "DistributionModules", LocalDistributionModules)

    with core.bind():
      before_install = await host.status(peer, name)
      assert before_install.peer_id == peer
      assert before_install.supported_distributions == ("python",)
      assert before_install.extensions == ()
      await host.select(name, "python", version, peer_id=peer)
      (installed,) = (await host.status(uuid.uuid4(), name)).extensions
      assert installed.name == name
      assert installed.distribution is None and installed.version is None
      assert not installed.enabled and not installed.running

      if startup_restore:
        await store.set_participation_enabled(peer, name, True)
      try:
        async with httpx.AsyncClient(
          transport=httpx.ASGITransport(app=app), base_url="http://race.test"
        ) as client:
          assert (await client.get(probe)).status_code == 404
          startup = asyncio.create_task(
            host.start_enabled(app)
            if startup_restore
            else host.enable(name, peer_id=peer, app=app)
          )
          try:
            await asyncio.wait_for(published.wait(), 5)
            assert (await client.get(probe)).json() == {"ready": True}
            await store.set_participation_enabled(peer, name, False)
          finally:
            finish_startup.set()
            if startup_restore:
              await startup
            else:
              with pytest.raises(
                ExtensionStateConflictError, match="changed while startup"
              ):
                await startup
          assert (await client.get(probe)).status_code == 404
          assert inbound.capability not in core.inbounds
          assert announcements == []
          selection = await store.get_participation(peer, name)
          assert (
            selection is not None and not selection.enabled and selection.version == version
          )
          await host.enable(name, peer_id=peer, app=app)
          assert (await client.get(probe)).json() == {"ready": True}
          other = ExtensionHost()
          await other.patch_config(name, {"newer_field": "keep"}, peer_id=peer)
          changed = await host.patch_config(name, {"left": "4"}, peer_id=peer)
          assert changed.config == {"left": 4, "newer_field": "keep"}
          await asyncio.gather(
            host.patch_config(name, {"left": "1"}, peer_id=peer),
            other.patch_config(name, {"right": 2}, peer_id=peer),
          )
          assert (await host.get(name)).config == {
            "left": 1,
            "right": 2,
            "newer_field": "keep",
          }
          result = await host.update_config(name, {"left": 3}, peer_id=peer)
          assert result.config == {"left": 3, "right": 0}
          with pytest.raises(pydantic.ValidationError):
            await host.patch_config(name, {"left": "invalid"}, peer_id=peer)
          assert Candidate.get_config() == Config(left=3)
          assert (await host.get(name)).config == result.config
          with pytest.raises(extension_main.ExtensionRestartRequiredError):
            await host.patch_config(name, {}, peer_id=uuid.uuid4())
          await host.disable(name, peer_id=peer)
          assert announcements == [inbound, None]

          # An identical inbound already owned by the Core is not ours to withdraw.
          assert PeerManager.register_inbound(inbound)
          await host.enable(name, peer_id=peer, app=app)
          await host.disable(name, peer_id=peer)
          assert core.inbounds[inbound.capability] is inbound
          assert announcements == [inbound, None]
      finally:
        await host.disable(name, peer_id=peer)
        await store.remove_participation(peer, name)
        await store.uninstall(name)

  with TestSession() as session:
    session.add(PeerModel(id=peer, name="startup-race-test"))
    session.commit()
  try:
    async_runner.run(scenario())
  finally:
    async_runner.run(core.aclose())
    with TestSession() as session:
      row = session.get(PeerModel, peer)
      if row is not None:
        session.delete(row)
      session.commit()


@pytest.mark.database
def test_stopping_source_drains_claim_and_leaves_new_work_for_another_peer(
  async_runner, monkeypatch
):
  from unittest.mock import AsyncMock, Mock, patch

  from extensions.github import Extension
  from extensions.github.stars import Source
  from inkcre_core.business.job import JobManager
  from inkcre_core.business.source import SourceManager, SOURCE_COLLECT_JOB_TYPE
  from inkcre_core.business.source.main import SourceNotFoundError
  from inkcre_core.schemas.job import JobModel

  name, version = f"test-{uuid.uuid4().hex}/github", "0.3.2"
  peers = (uuid.uuid4(), uuid.uuid4())
  cores = [
    Core(settings.database_url, options=replace(current_core().options, peer_id=p))
    for p in peers
  ]
  descriptor = release(name, version)
  registry = ReleaseReader({(name, version): descriptor})
  hosts = [
    ExtensionHost(
      release_client=registry,
      distribution_consumer=PipDistributionConsumer("https://registry.example"),
    )
    for _ in peers
  ]
  acquired = acquired_distribution(descriptor)
  monkeypatch.setattr(extension_main.AcquiredDistribution, "discover", lambda *_: acquired)
  modules = Mock(spec=extension_main.DistributionModules)
  modules.load.return_value = Extension
  monkeypatch.setattr(extension_main, "DistributionModules", lambda _: modules)
  collect = AsyncMock()
  monkeypatch.setattr(Source, "collect", collect)
  jobs: list[int] = []

  async def scenario():
    first, second = hosts
    app = fastapi.FastAPI()
    with cores[0].bind():
      await first.select(name, "python", version, peer_id=peers[0])
      with patch.object(
        first.store,
        "update_participation_config_schema",
        side_effect=RuntimeError("schema failed"),
      ):
        with pytest.raises(RuntimeError, match="schema failed"):
          await first.enable(name, peer_id=peers[0], app=app)
      (failed,) = (await first.status(peers[0], name)).extensions
      assert failed.enabled and not failed.running and failed.loaded_version == version
      source = await SourceManager.create(
        "extensions.github.stars.Source", config={"github_token": "unused"}
      )
      assert source.id is not None
      source_id = source.id
      JobManager.start()

      async def submit():
        job = await JobManager.create(SOURCE_COLLECT_JOB_TYPE, {"source": source_id})
        assert job.id is not None
        jobs.append(job.id)
        return job.id

      before = await submit()
      assert not await JobManager.run(before)
      pin = await first.enable(name, peer_id=peers[0])
      assert pin.config_schema
      assert await first.select(name, "python", version, peer_id=peers[0]) == pin
      entered, resume = asyncio.Event(), asyncio.Event()
      claim = JobManager._claim

      async def delayed_claim(job_id):
        entered.set()
        await resume.wait()
        return await claim(job_id)

      with patch.object(JobManager, "_claim", delayed_claim):
        work = asyncio.create_task(JobManager.run(before))
        await asyncio.wait_for(entered.wait(), 5)
        with patch.object(settings, "peer_http_timeout_seconds", 0.01):
          with pytest.raises(ExtensionStateConflictError, match="active work"):
            await first.disable(name, peer_id=peers[0])
        assert first.running[name].phase == "active"
        stopping = asyncio.create_task(first.disable(name, peer_id=peers[0]))
        await asyncio.sleep(0)
        assert not stopping.done()
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
          await stopping
        assert first.running[name].phase == "active"
        stopping = asyncio.create_task(first.disable(name, peer_id=peers[0]))
        await asyncio.sleep(0)
        assert not await asyncio.wait_for(JobManager.run(await submit()), 2)
        resume.set()
        assert await work
        await stopping
      collect.assert_awaited_once()
      pending = await submit()
      assert not await JobManager.run(pending)
      with pytest.raises(SourceNotFoundError):
        await SourceManager.get_source_ins(source_id)
    with cores[1].bind():
      await second.select(name, "python", version, peer_id=peers[1])
      await second.enable(name, peer_id=peers[1], app=app)
      JobManager.start()
      assert await JobManager.run(pending)
      assert not await JobManager.run(pending)
      await second.disable(name, peer_id=peers[1])
    with cores[0].bind():
      await first.enable(name, peer_id=peers[0])
      assert await JobManager.run(jobs[1])
      assert collect.await_count == 3
      with cores[1].bind():
        assert await SourceManager.delete(source_id)
      with pytest.raises(SourceNotFoundError, match="does not exist"):
        await SourceManager.get_source_ins(source_id)

  with TestSession() as session:
    for peer in peers:
      session.add(PeerModel(id=peer, name="claim-drain-test"))
    session.commit()
  try:
    async_runner.run(scenario())
  finally:
    for host, core in zip(hosts, cores, strict=True):
      with core.bind():
        async_runner.run(host.close_running())
      async_runner.run(core.aclose())
    with TestSession() as session:
      for model, ids in [(JobModel, jobs), (PeerModel, peers), (ExtensionModel, [name])]:
        for key in ids:
          row = session.get(model, key)
          if row is not None:
            session.delete(row)
      session.commit()
