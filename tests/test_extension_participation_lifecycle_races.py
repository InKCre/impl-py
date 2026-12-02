"""A persisted intent change during startup withdraws the real Extension endpoint."""

import asyncio
from dataclasses import replace
import uuid

import fastapi
import httpx
import pytest

from app.business.extension import main as extension_main
from app.business.extension.distribution import PipDistributionConsumer
from app.business.extension.errors import ExtensionStateConflictError
from app.business.extension.main import ExtensionBase, ExtensionHost
from app.business.extension.state import ExtensionStateService
from app.core import CoreMiddleware
from app.settings import settings
from inkcre_core import Core, current_core
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.peer import PeerModel
from tests.database import TestSession
from tests.test_extension_startup_provision import (
  acquired_distribution,
  release,
  ReleaseReader,
)


@pytest.mark.database
def test_concurrent_peer_selections_preserve_each_others_installation(async_runner):
  python_peer, native_peer = uuid.uuid4(), uuid.uuid4()
  name = f"inkcre/concurrent-{python_peer.hex}"
  source = "https://github.com/InKCre/impl-py"
  store = ExtensionStateService()

  async def scenario():
    await store.ensure(name, "Concurrent selections test")
    python, native = await asyncio.gather(
      store.select_participation(
        python_peer, name, "python", "1.2.3", source_repository=source
      ),
      store.select_participation(native_peer, name, "kotlin_apk", "4.5.6"),
    )
    assert await store.list_participations(python_peer) == (python,)
    assert await store.list_participations(native_peer) == (native,)
    assert python.source_repository == source
    assert native.source_repository is None

    enabled, configured = await asyncio.gather(
      store.set_participation_enabled(python_peer, name, True),
      store.update_participation_config_schema(native, {"type": "object"}),
    )
    assert enabled.enabled and enabled.source_repository == source
    assert configured.config_schema == {"type": "object"}
    with pytest.raises(ExtensionStateConflictError, match="Cannot change"):
      await store.select_participation(python_peer, name, "python", "1.2.3")
    await store.remove_participation(native_peer, name)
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

    class Candidate(ExtensionBase, ext_id=extension_id):
      @classmethod
      def api_dependencies(cls) -> list:
        return []

      @classmethod
      def _register_apis(cls, router: fastapi.APIRouter) -> None:
        @router.get("/probe")
        async def get_probe():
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

    # Replace Registry and installed-module discovery; keep Host startup, Core
    # transactions, runtime resource claims and route publication real.
    monkeypatch.setattr(
      extension_main.AcquiredDistribution, "discover", lambda *_: acquired
    )
    monkeypatch.setattr(extension_main, "DistributionModules", LocalDistributionModules)

    with core.bind():
      before_install = await host.status(peer, name)
      assert before_install.peer_id == peer
      assert before_install.supported_distributions == ("python",)
      assert before_install.extensions == ()
      await store.ensure(name, "Race test")
      (installed,) = (await host.status(peer, name)).extensions
      assert installed.name == name
      assert installed.distribution is None and installed.version is None
      assert not installed.enabled and not installed.running

      await store.select_participation(peer, name, "python", version)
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
            # An independent DB operation commits the intent while this task is waiting.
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
          selection = await store.get_participation(peer, name)
          assert (
            selection is not None and not selection.enabled and selection.version == version
          )
          # A later enable must acquire the same runtime claim and publish again.
          await host.enable(name, peer_id=peer, app=app)
          assert (await client.get(probe)).json() == {"ready": True}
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
