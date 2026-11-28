import os
from pathlib import Path
from types import SimpleNamespace
import typing

import pytest
import fastapi
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from fastapi.testclient import TestClient

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.context import current_core
from inkcre_core.schemas.extension import (
  DisableExtensionCommand,
  EnableExtensionCommand,
  ExtensionModel,
  ExtensionPeerParticipationModel,
)
from inkcre_core.schemas.peer import PeerModel
from tests.database import TestSession

from app.business.extension import main as extension_main
from app.business.extension.errors import (
  ExtensionAcquisitionError,
  ExtensionCompatibilityError,
)
from app.business.extension.main import ExtensionHost
from app.business.peer import PeerHTTPInbound


def release(name: str, version: str) -> dict:
  leaf = name.rsplit("/", 1)[-1].replace("-", "_")
  project = f"inkcre-ext-{leaf.replace('_', '-')}"
  module = f"inkcre_ext_{leaf}"
  return {
    "name": name,
    "nickname": leaf.title(),
    "version": version,
    "state": "published",
    "distribution": "python",
    "python": {
      "project": project,
      "host_sdk": "core-py",
      "host_sdk_version": ">=0.2.0 <0.4.0",
      "entry_point": {
        "group": "inkcre.core.extensions",
        "name": leaf,
        "object": f"{module}:{leaf.title()}",
      },
      "simple_url": f"https://registry.example/simple/{project}/",
    },
  }


class DistributionConsumer:
  def __init__(self) -> None:
    self.downloads: list[tuple[str, str]] = []
    self.applications: list[tuple[str, str]] = []
    self.installed: dict[tuple[str, str], typing.Any] = {}
    self.on_download = None
    self.on_apply = None

  def download(self, descriptor, _association, _host_version, wheel_dir: Path) -> Path:
    self.downloads.append((descriptor.name, descriptor.version))
    if self.on_download is not None:
      self.on_download(descriptor)
    wheel = wheel_dir / "downloaded.whl"
    wheel.write_text(f"{descriptor.name}@{descriptor.version}")
    return wheel

  def apply(self, wheel, descriptor, _association, _host_version):
    assert wheel.read_text() == f"{descriptor.name}@{descriptor.version}"
    key = (descriptor.name, descriptor.version)
    self.applications.append(key)
    acquired = SimpleNamespace(
      record=SimpleNamespace(
        python=descriptor.python,
        host_sdk=SimpleNamespace(
          name="core-py", version=descriptor.python.host_sdk_version
        ),
      )
    )
    self.installed[key] = acquired
    if self.on_apply is not None:
      self.on_apply(descriptor)
    return acquired


@pytest.fixture
def pin(isolated_database_runtime):
  peer_id = extension_main.PeerManager.get_current_peer_ref()
  with TestSession() as db:
    db.add(
      PeerModel(
        id=peer_id,
        name="restore",
        config={
          "extension_registry_url": "https://registry.example",
        },
      )
    )
    db.commit()

  def persist(name, version, *, enabled=True, distribution="python"):
    with TestSession() as db:
      if db.get(ExtensionModel, name) is None:
        db.add(ExtensionModel(name=name))
        db.flush()
      db.merge(
        ExtensionPeerParticipationModel(
          peer_id=peer_id,
          name=name,
          version=version,
          enabled=enabled,
          distribution=distribution,
        )
      )
      db.commit()

  return persist


@pytest.fixture
def packages(monkeypatch):
  """Serve fixed Registry documents and isolate the shared interpreter from pip."""
  origin = "https://registry.example"
  packages = DistributionConsumer()
  releases = {
    f"{origin}/v2/extensions/inkcre/mail/distributions/python/releases/0.3.3": release(
      "inkcre/mail", "0.3.3"
    ),
    f"{origin}/v2/extensions/inkcre/rss/distributions/python/releases/0.2.2": release(
      "inkcre/rss", "0.2.2"
    ),
  }

  def registry_get(url, *, timeout):
    document = releases[url]
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: document)

  def consumer_for(registry_origin):
    assert registry_origin == origin
    return packages

  monkeypatch.setattr("requests.get", registry_get)
  monkeypatch.setattr(extension_main, "PipDistributionConsumer", consumer_for)
  monkeypatch.setattr(
    extension_main.AcquiredDistribution,
    "discover",
    lambda name, version, _host_version: packages.installed.get((name, version)),
  )
  return packages


@pytest.mark.parametrize("change_during", ["download", "apply"])
def test_startup_stops_when_exact_enabled_pin_changes_during_restore(
  pin,
  async_runner,
  packages,
  change_during: typing.Literal["download", "apply"],
) -> None:
  pin("inkcre/mail", "0.3.3")
  setattr(packages, f"on_{change_during}", lambda _: pin("inkcre/mail", "0.3.2"))
  host = ExtensionHost()

  with pytest.raises(extension_main.ExtensionStateConflictError, match="changed"):
    async_runner.run(host.provision_enabled_distributions())

  (current,) = async_runner.run(
    host.status(extension_main.PeerManager.get_current_peer_ref())
  ).extensions
  assert current.version == "0.3.2"
  assert packages.applications == (
    [] if change_during == "download" else [("inkcre/mail", "0.3.3")]
  )


@pytest.mark.parametrize("cold_restore", [True, False], ids=["legacy-restore", "enable"])
def test_startup_withdraws_published_route_when_another_peer_disables_the_pin(
  pin, async_runner, packages, monkeypatch, cold_restore
):
  name = "inkcre/mail"
  peer = extension_main.PeerManager.get_current_peer_ref()
  host = ExtensionHost()
  app = fastapi.FastAPI()
  pin(name, "0.3.3", distribution=None if cold_restore else "python")
  async_runner.run(host.provision_enabled_distributions())
  if not cold_restore:
    async_runner.run(host.store.set_participation_enabled(peer, name, False))
  disable_during_start = True
  closed = []

  class Probe(extension_main.ExtensionBase, ext_id="mail"):
    @classmethod
    def api_dependencies(cls):
      return []

    @classmethod
    def _register_apis(cls, router):
      router.add_api_route("/probe", lambda: "available")

    @classmethod
    async def on_start_async(cls, app):
      await super().on_start_async(app)
      if disable_during_start:
        assert client.get("/mail/probe").json() == "available"
        # Commit through a separate transaction while the current Host is starting.
        await host.store.set_participation_enabled(peer, name, False)

    @classmethod
    async def on_close(cls):
      closed.append(True)

  # Use a test entry point in place of installing a wheel in the runner.
  monkeypatch.setattr(
    extension_main,
    "DistributionModules",
    lambda _: SimpleNamespace(
      load=lambda base: Probe,
      assert_origins=lambda: None,
    ),
  )
  with TestClient(app) as client:
    try:
      if cold_restore:
        async_runner.run(host.start_enabled(app))
      else:
        with pytest.raises(
          extension_main.ExtensionStateConflictError, match="changed while startup"
        ):
          async_runner.run(host.enable(name, peer_id=peer, app=app))
      (row,) = async_runner.run(host.status(peer, name)).extensions
      assert (row.distribution, row.version, row.enabled, row.running) == (
        "python",
        "0.3.3",
        False,
        False,
      )
      assert closed == [True]
      assert client.get("/mail/probe").status_code == 404
      disable_during_start = False
      async_runner.run(host.enable(name, peer_id=peer, app=app))
      assert client.get("/mail/probe").json() == "available"
    finally:
      async_runner.run(host.close_running())


@pytest.fixture
def running_probe(pin, async_runner, packages, monkeypatch):
  name = "inkcre/mail"
  peer = extension_main.PeerManager.get_current_peer_ref()
  app = fastapi.FastAPI()
  host = ExtensionHost()
  events = []
  probe = SimpleNamespace(name=name, peer=peer, host=host, events=events, close_error=None)

  def enabled_in_database():
    with TestSession() as db:
      selection = db.get(ExtensionPeerParticipationModel, {"name": name, "peer_id": peer})
      assert selection is not None
      return selection.enabled

  class Probe(extension_main.ExtensionBase, ext_id="mail"):
    @classmethod
    def api_dependencies(cls):
      return []

    @classmethod
    def _register_apis(cls, router):
      router.add_api_route("/probe", lambda: "available")

    @classmethod
    def peer_inbounds(cls):
      return (
        PeerHTTPInbound(
          capability="test.extension.disable.probe.v1", method="GET", path="/mail/probe"
        ),
      )

    @classmethod
    async def on_start_async(cls, app):
      await super().on_start_async(app)
      events.append(("start", enabled_in_database()))

    @classmethod
    async def on_close(cls):
      events.append(("close", enabled_in_database()))
      if probe.close_error is not None:
        raise probe.close_error

  monkeypatch.setattr(
    extension_main,
    "DistributionModules",
    lambda _: SimpleNamespace(load=lambda base: Probe, assert_origins=lambda: None),
  )
  pin(name, "0.3.3")
  async_runner.run(host.provision_enabled_distributions())
  with TestClient(app) as client:
    async_runner.run(host.start_enabled(app))
    assert client.get("/mail/probe").json() == "available"
    probe.client = client
    try:
      yield probe
    finally:
      probe.close_error = None
      async_runner.run(host.close_running())


@pytest.mark.parametrize("reenable", [False, True], ids=["disable-retry", "reenable"])
def test_disable_persists_intent_before_failed_cleanup_and_allows_retry(
  running_probe, async_runner, monkeypatch, reenable
):
  probe = running_probe
  disable = DisableExtensionCommand(action="disable", extension=probe.name)
  close_error = RuntimeError("close callback failed")
  refresh_error = RuntimeError("advertisement refresh failed")
  probe.close_error = close_error

  async def refresh(_ttl):
    assert probe.client.get("/mail/probe").status_code == 404
    assert "test.extension.disable.probe.v1" not in current_core().inbounds
    raise refresh_error

  monkeypatch.setattr(extension_main.PeerManager, "refresh_self", refresh)
  with pytest.raises(ExceptionGroup) as caught:
    async_runner.run(probe.host.manage_local(disable))
  assert caught.value.exceptions == (close_error, refresh_error)
  assert probe.events == [("start", True), ("close", False)]
  (failed,) = async_runner.run(probe.host.status(probe.peer, probe.name)).extensions
  assert (failed.enabled, failed.running, failed.error) == (False, True, str(close_error))

  cold = ExtensionHost()
  cold_app = fastapi.FastAPI()
  async_runner.run(cold.start_enabled(cold_app))
  (restored,) = async_runner.run(cold.status(probe.peer, probe.name)).extensions
  assert (restored.enabled, restored.running) == (False, False)
  assert TestClient(cold_app).get("/mail/probe").status_code == 404

  probe.close_error = None

  async def refresh_ok(_ttl):
    pass

  monkeypatch.setattr(extension_main.PeerManager, "refresh_self", refresh_ok)
  if reenable:
    enable = EnableExtensionCommand(action="enable", extension=probe.name)
    (retried,) = async_runner.run(probe.host.manage_local(enable)).extensions
    assert (retried.enabled, retried.running, retried.error) == (True, True, None)
    assert probe.events[-2:] == [("close", True), ("start", True)]
    assert probe.client.get("/mail/probe").json() == "available"
  else:
    (retried,) = async_runner.run(probe.host.manage_local(disable)).extensions
    assert (retried.enabled, retried.running, retried.error) == (False, False, None)
    assert probe.events[-1] == ("close", False)
    assert probe.client.get("/mail/probe").status_code == 404
    assert async_runner.run(probe.host.manage_local(disable)).extensions == (retried,)
    assert probe.events.count(("close", False)) == 2


def test_disable_retry_does_not_report_a_stale_advertisement_error(
  running_probe, async_runner, monkeypatch
):
  probe = running_probe

  async def refresh(_ttl):
    raise RuntimeError("advertisement refresh failed")

  monkeypatch.setattr(extension_main.PeerManager, "refresh_self", refresh)
  command = DisableExtensionCommand(action="disable", extension=probe.name)
  with pytest.raises(RuntimeError, match="advertisement refresh failed"):
    async_runner.run(probe.host.manage_local(command))
  (retried,) = async_runner.run(probe.host.manage_local(command)).extensions
  assert (retried.enabled, retried.running, retried.error) == (False, False, None)
  assert probe.events == [("start", True), ("close", False)]


def test_disable_leaves_runtime_running_when_database_rejects_intent(
  running_probe, async_runner
):
  probe = running_probe
  with TestSession() as db:
    database = db.connection().engine.url.database
  admin = sa.engine.make_url(os.environ["INKCRE_TEST_POSTGRES_ADMIN_URL"]).set(
    database=database, drivername="postgresql+psycopg"
  )
  engine = sa.create_engine(admin)
  try:
    with engine.begin() as db:
      db.exec_driver_sql(
        "ALTER TABLE inkcre.extension_peer_participations "
        "ADD CONSTRAINT test_disable_write_refused CHECK (enabled)"
      )
  finally:
    engine.dispose()

  command = DisableExtensionCommand(action="disable", extension=probe.name)
  with pytest.raises(IntegrityError, match="test_disable_write_refused"):
    async_runner.run(probe.host.manage_local(command))
  (unchanged,) = async_runner.run(probe.host.status(probe.peer, probe.name)).extensions
  assert (unchanged.enabled, unchanged.running) == (True, True)
  assert probe.events == [("start", True)]
  assert probe.client.get("/mail/probe").json() == "available"


def test_startup_rejects_enabled_module_federation_without_mutation(
  pin, async_runner, packages
) -> None:
  pin("inkcre/mail", "0.3.3", distribution="module_federation")
  host = ExtensionHost()

  with pytest.raises(ExtensionCompatibilityError, match="module_federation"):
    async_runner.run(host.provision_enabled_distributions())

  (row,) = async_runner.run(
    host.status(extension_main.PeerManager.get_current_peer_ref())
  ).extensions
  assert (row.distribution, row.version, row.enabled) == (
    "module_federation",
    "0.3.3",
    True,
  )
  assert packages.downloads == packages.applications == []


@pytest.mark.parametrize("fail_second_download", [False, True])
def test_startup_stages_all_exact_wheels_before_changing_the_environment(
  pin, async_runner, packages, fail_second_download
):
  pin("inkcre/mail", "0.3.3", distribution=None)
  pin("inkcre/rss", "0.2.2")
  pin("inkcre/disabled", "1.0.0", enabled=False)
  async_runner.run(
    DeploymentConfigService.replace(
      "extension.registry",
      "extension.registry.config.v1",
      {"extension_registry_url": "https://deployment.registry.example"},
    )
  )
  host = ExtensionHost()

  if fail_second_download:

    def fail_at_second(_descriptor):
      if len(packages.downloads) == 2:
        raise ExtensionAcquisitionError("second wheel download failed")

    packages.on_download = fail_at_second
    with pytest.raises(ExtensionAcquisitionError, match="second wheel download failed"):
      async_runner.run(host.provision_enabled_distributions())
    assert packages.applications == []
    return

  async_runner.run(host.provision_enabled_distributions())

  expected = {("inkcre/mail", "0.3.3"), ("inkcre/rss", "0.2.2")}
  assert sorted(packages.downloads) == sorted(expected)
  assert sorted(packages.applications) == sorted(expected)


def test_container_web_checks_readiness_and_provisions_before_exec(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  import app.database_contract.readiness as readiness
  import scripts.container as container
  from app.business.extension.main import EXTENSION_HOST

  events: list[str] = []

  class Ready:
    ready = True
    reason = "ready"

  async def provision() -> None:
    events.append("provision")

  def exec_process(_executable: str, _arguments: list[str]) -> None:
    events.append("exec")
    raise RuntimeError("process replaced")

  def check_ready() -> Ready:
    events.append("ready")
    return Ready()

  monkeypatch.setattr(readiness, "check_database_contract", check_ready)
  monkeypatch.setattr(EXTENSION_HOST, "provision_enabled_distributions", provision)
  monkeypatch.setattr(container.os, "execvp", exec_process)
  monkeypatch.setenv("PORT", "8000")

  with pytest.raises(RuntimeError, match="process replaced"):
    container._web()

  assert events == ["ready", "provision", "exec"]


def test_startup_rejects_runtime_dependency_downgrade(
  pin,
  async_runner,
  packages,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  pin("inkcre/mail", "0.3.3")
  host = ExtensionHost()
  runtime = SimpleNamespace(
    metadata={"Name": "inkcre-extension-runtime-core-py"},
    version="0.2.0",
  )
  monkeypatch.setattr(extension_main.importlib.metadata, "distributions", lambda: [runtime])
  packages.on_apply = lambda _: setattr(runtime, "version", "0.1.5")

  with pytest.raises(ExtensionCompatibilityError, match="inkcre-extension-runtime-core-py"):
    async_runner.run(host.provision_enabled_distributions())
