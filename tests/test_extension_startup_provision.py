import asyncio
from functools import partial
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import socket
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import typing
import uuid

import pytest
from inkcre_extension_runtime_core_py.generated.registry import NativeReleaseRecord

from app.business.extension import main as extension_main
from app.business.extension.errors import ExtensionCompatibilityError
from app.business.extension.main import ExtensionHost
from app.business.extension.state import (
  ExtensionParticipation,
  ExtensionStore,
  InstalledExtension,
  require_enabled_selection,
)
from tests.extension_releases import ReleaseReader, install_release, release

PEER_ID = uuid.UUID("00000000-0000-4000-8000-000000000118")


class SelectionStore(ExtensionStore):
  def __init__(self, *selections: ExtensionParticipation) -> None:
    self.selections = list(selections)

  async def list_participations(self, peer_id: uuid.UUID):
    assert peer_id == PEER_ID
    return tuple(self.selections)

  async def get_participation(self, peer_id: uuid.UUID, name: str):
    assert peer_id == PEER_ID
    return next((row for row in self.selections if row.name == name), None)

  async def get_activation(self, selection: ExtensionParticipation):
    current = await self.get_participation(selection.peer_id, selection.name)
    return InstalledExtension(name=selection.name), require_enabled_selection(
      selection, current
    )


class DistributionConsumer:
  def __init__(self, site: Path) -> None:
    self.site = site
    self.downloads: list[tuple[str, str]] = []
    self.download_dirs: list[Path] = []
    self.applications: list[tuple[str, str]] = []
    self.on_download: typing.Callable[[NativeReleaseRecord], object] | None = None
    self.on_apply: typing.Callable[[NativeReleaseRecord], object] | None = None

  def download(
    self,
    release: NativeReleaseRecord,
    association: extension_main.PythonReleaseDescriptor,
    host_version: str,
    wheel_dir: Path,
  ) -> Path:
    self.downloads.append((release.name, release.version))
    self.download_dirs.append(wheel_dir)
    if self.on_download is not None:
      self.on_download(release)
    return wheel_dir / f"{release.name.rsplit('/', 1)[-1]}-{release.version}.whl"

  def apply(
    self,
    extension_wheel: Path,
    release: NativeReleaseRecord,
    association: extension_main.PythonReleaseDescriptor,
    host_version: str,
  ) -> extension_main.AcquiredDistribution:
    key = (release.name, release.version)
    self.applications.append(key)
    acquired = install_release(self.site, release)
    if self.on_apply is not None:
      self.on_apply(release)
    return acquired


@pytest.fixture
def wheels(extension_site: Path) -> DistributionConsumer:
  return DistributionConsumer(extension_site)


def participation(
  name: str,
  version: str,
  *,
  enabled: bool = True,
  distribution: typing.Literal["python", "module_federation"] | None = "python",
) -> ExtensionParticipation:
  return ExtensionParticipation(
    name=name,
    peer_id=PEER_ID,
    distribution=distribution,
    version=version,
    enabled=enabled,
  )


@pytest.fixture(autouse=True)
def current_peer(monkeypatch: pytest.MonkeyPatch, application_core_scope) -> None:
  monkeypatch.setattr(application_core_scope, "admit", None)
  monkeypatch.setattr(
    extension_main.PeerManager,
    "get_current_peer_ref",
    staticmethod(lambda: PEER_ID),
  )


@pytest.mark.parametrize("distribution", ["python", None])
async def test_startup_provisions_only_enabled_exact_python_selections(
  wheels: DistributionConsumer,
  distribution: typing.Literal["python"] | None,
) -> None:
  selected = participation("inkcre/mail", "0.3.3", distribution=distribution)
  rss = participation("inkcre/rss", "0.2.2")
  disabled = participation("inkcre/disabled", "0.2.2", enabled=False)
  pins = [selected, rss]
  expected = [(pin.name, pin.version) for pin in pins]
  resolver = ReleaseReader(*(release(*pair) for pair in expected))
  store = SelectionStore(*pins, disabled)
  downloads = threading.Barrier(2, timeout=5)
  wheels.on_download = lambda _release: downloads.wait()
  host = ExtensionHost(store=store, release_client=resolver, distribution_consumer=wheels)
  assert await host.provision_enabled_distributions() is True
  assert sorted(resolver.lookups) == sorted(wheels.downloads) == expected
  assert len(set(wheels.download_dirs)) == 2
  assert wheels.applications == expected
  assert store.selections == [*pins, disabled]


@pytest.mark.parametrize("installed_by_selected_repository", [True, False])
async def test_installed_github_pin_requires_repository_proof_before_offline_reuse(
  monkeypatch: pytest.MonkeyPatch,
  extension_site: Path,
  installed_by_selected_repository: bool,
  started: list[str],
  caplog: pytest.LogCaptureFixture,
) -> None:
  selected = participation("inkcre/mail", "0.4.0").model_copy(
    update={"source_repository": "https://github.com/InKCre/impl-py"}
  )
  descriptor = release(selected.name, selected.version)
  owner = "InKCre" if installed_by_selected_repository else "other"
  direct_url = {
    "url": (
      f"file:///stage/inkcre-github-release/{owner}/impl-py/"
      "inkcre_ext_mail-0.4.0-py3-none-any.whl"
    ),
    "archive_info": {"hashes": {"sha256": "0" * 64}},
  }
  record = install_release(extension_site, descriptor, direct_url).record

  registry = AsyncMock(side_effect=ValueError("invalid URL with private input"))
  store = SelectionStore(selected)
  github_lookups = []

  def verify_github(repository, name, version, _directory, *, installed):
    github_lookups.append((repository, name, version))
    assert installed.record == record
    return extension_main.release_from_record(record), None

  monkeypatch.setattr(extension_main, "stage_github_distribution", verify_github)
  host = ExtensionHost(store=store, registry_origin_resolver=registry)
  assert await host.provision_enabled_distributions() is False
  result = await host._acquire(selected)
  assert result.association.project == "inkcre-ext-mail"
  assert result.acquired.record == record
  registry.assert_not_awaited()
  expected = (selected.source_repository, selected.name, selected.version)
  assert github_lookups == (
    [] if installed_by_selected_repository else [expected, expected]
  )

  # A broken Registry must not block the same GitHub pin in a mixed installation.
  store.selections.append(participation("inkcre/rss", "0.2.2"))
  install_release(extension_site, release("inkcre/rss", "0.2.2"))
  assert not await host.provision_enabled_distributions()
  await host.start_enabled(extension_main.fastapi.FastAPI())
  assert started == [selected.name]
  assert "Could not configure the Peer Extension Registry" in caplog.text
  assert "private input" not in caplog.text


@pytest.mark.parametrize("change_during", ["download", "apply"])
async def test_startup_stops_when_exact_enabled_pin_changes_during_restore(
  wheels: DistributionConsumer,
  change_during: typing.Literal["download", "apply"],
) -> None:
  selected = participation("inkcre/mail", "0.3.3")
  replacement = participation("inkcre/mail", "0.3.2")
  store = SelectionStore(selected)
  setattr(
    wheels,
    f"on_{change_during}",
    lambda _descriptor: store.selections.__setitem__(0, replacement),
  )
  resolver = ReleaseReader(release("inkcre/mail", "0.3.3"))
  host = ExtensionHost(
    store=store,
    release_client=resolver,
    distribution_consumer=wheels,
  )

  with pytest.raises(extension_main.ExtensionStateConflictError, match="changed"):
    await host.provision_enabled_distributions()

  assert store.selections == [replacement]
  assert wheels.applications == (
    [] if change_during == "download" else [("inkcre/mail", "0.3.3")]
  )


async def test_dependency_conflict_keeps_serving_without_exposing_pip_credentials(
  extension_site, monkeypatch
):
  from app.business.extension import distribution

  candidate = release("inkcre/mail", "0.3.3")
  host = ExtensionHost(
    store=SelectionStore(),
    release_client=ReleaseReader(candidate),
    registry_origin_resolver=AsyncMock(return_value="https://registry.example"),
  )
  host.pause_peer_execution = AsyncMock()
  monkeypatch.setattr(
    distribution.PeerPip, "download", lambda *args: extension_site / "mail.whl"
  )

  def conflict(command, **_):
    assert "--dry-run" in command
    return CompletedProcess(
      command, 1, "", "ResolutionImpossible: https://user:secret@repo.invalid"
    )

  monkeypatch.setattr(distribution.subprocess, "run", conflict)
  with pytest.raises(distribution.WheelPlanError) as error:
    await host.select(candidate.name, "python", candidate.version, peer_id=PEER_ID)
  assert str(error.value) == "pip exited with status 1 (dependency conflict)"
  host.pause_peer_execution.assert_not_awaited()


@pytest.fixture
def online_selection(wheels, monkeypatch):
  candidate = release("inkcre/mail", "0.3.3")
  store = Mock(spec=ExtensionStore, get_participation=AsyncMock(return_value=None))
  host = ExtensionHost(
    store=store, release_client=ReleaseReader(candidate), distribution_consumer=wheels
  )
  host.pause_peer_execution = AsyncMock()
  restart = Mock()
  monkeypatch.setattr(extension_main, "request_process_restart", restart)
  select = partial(
    host.select, candidate.name, "python", candidate.version, peer_id=PEER_ID
  )
  return select, store.select_participation, restart


@pytest.mark.parametrize("phase", ["download", "apply"])
async def test_cancelled_selection_finishes_using_the_wheel_before_cleanup(
  phase, wheels, online_selection
):
  select, save, restart = online_selection
  loop = asyncio.get_running_loop()
  entered, release_worker = asyncio.Event(), threading.Event()

  def hold_wheel(_release):
    loop.call_soon_threadsafe(entered.set)
    assert release_worker.wait(5)

  setattr(wheels, f"on_{phase}", hold_wheel)
  selection = asyncio.create_task(select())
  try:
    await asyncio.wait_for(entered.wait(), 5)
    selection.cancel()
    await asyncio.sleep(0)
    assert wheels.download_dirs[0].is_dir()
  finally:
    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
      await selection
  assert not wheels.download_dirs[0].exists()
  save.assert_not_awaited()
  assert restart.call_count == int(phase == "apply")


@pytest.fixture
def started(monkeypatch) -> list[str]:
  names = []

  async def start(_host, _app, _state, pin, _association, installed):
    assert (installed.record.name, installed.record.version) == (pin.name, pin.version)
    names.append(pin.name)
    return SimpleNamespace(phase="starting")

  monkeypatch.setattr(ExtensionHost, "_start_acquired", start)
  return names


async def test_cold_start_keeps_serving_when_one_registry_pin_is_unavailable(
  wheels, started
) -> None:
  unavailable = participation("inkcre/caldav", "0.3.0", distribution=None)
  healthy = participation("inkcre/mail", "0.3.3")
  store = SelectionStore(unavailable, healthy)
  resolver = ReleaseReader(release("inkcre/mail", "0.3.3"))
  host = ExtensionHost(
    store=store,
    release_client=resolver,
    distribution_consumer=wheels,
  )
  await host.provision_enabled_distributions()
  await host.start_enabled(extension_main.fastapi.FastAPI())

  assert wheels.applications == [(healthy.name, healthy.version)]
  assert started == [healthy.name]
  assert store.selections == [unavailable, healthy]


async def test_cold_start_prepares_concurrently_and_rechecks_intent_before_ordered_hooks(
  monkeypatch,
  extension_site,
  started,
) -> None:
  first = participation("inkcre/accounting", "0.2.1")
  changed = participation("inkcre/caldav", "0.7.0")
  last = participation("inkcre/mail", "0.8.2")
  store = SelectionStore(first, changed, last)
  ready = threading.Event()
  resolver = ReleaseReader(*(release(pin.name, pin.version) for pin in store.selections))
  for descriptor in resolver.releases.values():
    install_release(extension_site, descriptor)
  registry_origin = AsyncMock(return_value="https://registry.example")

  host = ExtensionHost(
    store=store,
    release_client=resolver,
    registry_origin_resolver=registry_origin,
  )

  get = resolver.get

  def lookup(name, version):
    if name == first.name:
      # A second lookup must be able to finish before this one.
      assert ready.wait(3)
    if name == last.name:
      store.selections[1] = changed.model_copy(update={"enabled": False})
      ready.set()
    return get(name, version)

  monkeypatch.setattr(resolver, "get", lookup)
  await host.start_enabled(extension_main.fastapi.FastAPI())

  registry_origin.assert_awaited_once()
  assert started == [first.name, last.name]
  assert isinstance(host._operations[changed.name], extension_main.Failure)


async def test_startup_rejects_enabled_module_federation_without_mutation() -> None:
  selected = participation("inkcre/mail", "0.3.3", distribution="module_federation")
  store = SelectionStore(selected)
  host = ExtensionHost(store=store)

  with pytest.raises(ExtensionCompatibilityError, match="module_federation"):
    await host.provision_enabled_distributions()

  assert store.selections == [selected]


def startup_host(monkeypatch, wheels, selections):
  resolver = ReleaseReader(*(release(pin.name, pin.version) for pin in selections))
  host = ExtensionHost(store=SelectionStore(*selections), release_client=resolver)
  monkeypatch.setattr(
    host, "_operation_consumers", AsyncMock(return_value=(resolver, wheels))
  )
  return host, resolver


@pytest.mark.parametrize(
  ("rejected", "partial_write"),
  [(None, False), ("inkcre/mail", False), ("inkcre/rss", False), ("inkcre/rss", True)],
)
async def test_default_startup_applies_or_isolates_staged_wheels(
  monkeypatch, wheels, started, rejected, partial_write
) -> None:
  selections = (
    participation("inkcre/mail", "0.3.3"),
    participation("inkcre/rss", "0.2.2"),
    participation("inkcre/caldav", "0.3.0"),
  )
  host, resolver = startup_host(monkeypatch, wheels, selections)
  existing = selections[-1]
  install_release(wheels.site, resolver.releases[existing.name, existing.version])
  install_release(wheels.site, release("inkcre/mail", "0.3.2"))
  calls = []
  reason = "pip exited with status 1"
  successful_writes = []

  def install(paths, constraints, protected):
    calls.append(tuple(path.name for path in paths))
    assert "inkcre-ext-caldav===0.3.0\n" in constraints.read_text()
    assert "inkcre-ext-caldav" in protected
    pins = [
      pin
      for pin in selections
      if f"{pin.name.split('/')[-1]}-{pin.version}.whl" in calls[-1]
    ]
    selected = {pin.name for pin in pins}
    assert ("inkcre-ext-mail" in protected) == ("inkcre/mail" not in selected)
    fails = rejected in selected
    if fails and not partial_write:
      raise extension_main.WheelPlanError(reason)
    for pin in pins:
      if pin.name == rejected:
        raise extension_main.WheelInstallError(reason)
      if pin.name not in successful_writes:
        if pin.name == "inkcre/mail":
          (wheels.site / "inkcre_ext_mail-0.3.2.dist-info").rename(wheels.site / "replaced")
        successful_writes.append(pin.name)
        install_release(wheels.site, resolver.releases[pin.name, pin.version])
    return SimpleNamespace(install=lambda: None)

  monkeypatch.setattr(extension_main, "plan_wheels", install)
  milestones = []
  assert (
    await host.provision_enabled_distributions(on_progress=lambda: milestones.append(True))
    is True
  )
  assert len(milestones) == len(selections) + (2 if rejected else 1)
  assert calls == [
    ("mail-0.3.3.whl", "rss-0.2.2.whl"),
    *([("mail-0.3.3.whl",), ("rss-0.2.2.whl",)] if rejected else []),
  ]
  assert wheels.applications == []
  assert successful_writes == [pin.name for pin in selections[:-1] if pin.name != rejected]

  completed = []
  await host.start_enabled(
    extension_main.fastapi.FastAPI(),
    on_extension_completed=lambda: completed.append(len(started)),
  )
  assert len(completed) == len(selections)
  assert started == [pin.name for pin in selections if pin.name != rejected]
  if rejected:
    assert host._operations[rejected] == extension_main.Failure("install", reason)
  else:
    assert await host.provision_enabled_distributions() is False
  assert not host.startup_install_failures


@pytest.mark.parametrize("schema_value, writes", [(True, False), (1, True)])
async def test_restored_schema_compares_json_types_and_ignores_key_order(
  schema_value, writes
):
  pin = participation("inkcre/mail", "0.3.3").model_copy(
    update={"config_schema": {"enum": [True], "title": "Options"}}
  )
  new_schema = {"title": "Options", "enum": [schema_value]}
  save = AsyncMock(return_value=pin.model_copy(update={"config_schema": new_schema}))
  store = Mock(spec=ExtensionStore, update_participation_config_schema=save)
  model = extension_main._ActiveExtensionModel(pin.name, {}, store, pin)
  await model.update_config_schema_async(new_schema)
  if writes:
    save.assert_awaited_once_with(pin, new_schema)
    assert model.selection.config_schema is not None
    assert type(model.selection.config_schema["enum"][0]) is int
  else:
    save.assert_not_awaited()


def test_container_web_hands_listening_socket_to_runner_with_preparation_enabled(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  import scripts.container as container

  def exec_process(_executable: str, arguments: list[str]) -> None:
    assert arguments[1:3] == ["run.py", "--fd"]
    assert arguments[4:] == ["--prepare-extensions"]
    fd = int(arguments[3])
    assert os.get_inheritable(fd)
    with socket.socket(fileno=os.dup(fd)) as listener:
      address = ("127.0.0.1", listener.getsockname()[1])
      with socket.create_connection(address, timeout=1):
        pass
    raise RuntimeError("process replaced")

  monkeypatch.setattr(container.os, "execvp", exec_process)
  monkeypatch.setenv("PORT", "0")
  with pytest.raises(RuntimeError, match="process replaced"):
    container._web()


async def test_environment_application_rejects_core_runtime_or_base_downgrade(
  wheels, online_selection
):
  select, save, restart = online_selection
  metadata = wheels.site / "runtime-0.2.0.dist-info" / "METADATA"
  metadata.parent.mkdir()

  def publish(version):
    metadata.write_text(f"Name: inkcre-extension-runtime-core-py\nVersion: {version}\n")

  publish("0.2.0")
  wheels.on_apply = lambda _: publish("0.1.5")
  with pytest.raises(
    extension_main.ExtensionEnvironmentApplicationRequiredError,
    match="remains paused.*inkcre-extension-runtime-core-py",
  ) as failure:
    await select()
  assert isinstance(failure.value.__cause__, ExtensionCompatibilityError)
  save.assert_not_awaited()
  restart.assert_not_called()


@pytest.mark.parametrize("code", [0, 20, 1, -15])
async def test_prepare_restarts_only_after_a_successful_write(monkeypatch, code):
  import run
  from app.runtime import ENVIRONMENT_UNCHANGED, RuntimePhase, RuntimeStatus

  bootstrap = AsyncMock()
  restart = Mock()

  async def wait():
    assert run.RUNTIME_STATUS.as_dict()["provisioning_completed"] == 2
    return code

  process = SimpleNamespace(wait=wait)
  failures = {"inkcre/mail": ["0.3.3", "pip exited with status 1 (dependency conflict)"]}

  async def spawn(*args, **kwargs):
    report = Path(args[-1])
    report.write_text(json.dumps(failures), encoding="utf-8")
    report.with_suffix(".progress").write_text("2", encoding="utf-8")
    return process

  host = SimpleNamespace(startup_install_failures={})
  monkeypatch.setattr(run, "EXTENSION_HOST", host)
  monkeypatch.setattr(run.asyncio, "create_subprocess_exec", spawn)
  monkeypatch.setattr(run, "check_database_readiness", lambda: SimpleNamespace(ready=True))
  monkeypatch.setattr(run, "bootstrap_runtime", bootstrap)

  def connect():
    assert run.RUNTIME_STATUS.ready
    return connection

  connection = AsyncMock()
  engine = SimpleNamespace(connect=Mock(side_effect=connect))
  monkeypatch.setattr(run.CORE, "engine", engine)
  monkeypatch.setattr(run, "request_process_restart", restart)
  monkeypatch.setattr(run, "RUNTIME_STATUS", RuntimeStatus())
  app = extension_main.fastapi.FastAPI()
  app.state.prepare_extensions = True
  await run.bootstrap_when_database_is_ready(app)
  assert run.RUNTIME_STATUS.as_dict()["provisioning_completed"] == 0
  assert host.startup_install_failures == (
    {name: tuple(failure) for name, failure in failures.items()}
    if code in (0, ENVIRONMENT_UNCHANGED)
    else {}
  )
  assert restart.call_count == int(code == 0)
  assert bootstrap.await_count == int(code == ENVIRONMENT_UNCHANGED)
  assert engine.connect.call_count == 2 * int(code == ENVIRONMENT_UNCHANGED)
  assert (run.RUNTIME_STATUS.phase == RuntimePhase.FAILED) == (
    code not in (0, ENVIRONMENT_UNCHANGED)
  )


async def test_disabled_reader_requires_saved_data_exact_selection_and_local_ownership(
  monkeypatch, tmp_path
):
  from unittest.mock import MagicMock

  pin = participation("inkcre/github", "0.3.2", enabled=False).model_copy(
    update={"config_schema": {"type": "object"}}
  )
  store = SelectionStore(pin)
  host = ExtensionHost(store=store)
  packages = extension_main._Packages()
  block_query = AsyncMock(return_value=False)
  graph = MagicMock()
  graph.return_value.__aenter__.return_value.blocks.has_resolver_prefix = block_query
  monkeypatch.setattr(extension_main, "graph_uow", graph)
  installed = MagicMock()
  installed.record.python.project = "inkcre-ext-github"
  installed.entry_point = SimpleNamespace(
    name="github", value="extensions.github:Extension"
  )
  installed.distribution.locate_file.return_value = tmp_path / "owned.py"
  discover = AsyncMock(return_value=installed)
  monkeypatch.setattr(extension_main._Packages, "find", discover)
  modules = MagicMock(spec=extension_main.DistributionModules)
  modules.package_name = "extensions.github"
  monkeypatch.setattr(extension_main, "DistributionModules", lambda _: modules)
  spec = SimpleNamespace(origin=tmp_path / "shadow.py")
  monkeypatch.setattr(extension_main.importlib.util, "find_spec", lambda _: spec)

  await host._restore_reader(pin, packages)
  block_query.assert_awaited_once_with("extensions.github.")
  block_query.return_value = True
  await host._restore_reader(pin.model_copy(update={"version": "9.9.9"}), packages)
  await host._restore_reader(
    pin.model_copy(update={"source_repository": "https://github.com/other/repo"}), packages
  )
  discover.assert_not_awaited()
  with pytest.raises(ExtensionCompatibilityError, match="shadowed"):
    await host._restore_reader(pin, packages)
  modules.load.assert_not_called()
  spec.origin = tmp_path / "owned.py"
  await host._restore_reader(pin, packages)
  extension = modules.load.return_value
  extension.load_decoders.assert_called_once_with()
  extension.on_start_async.assert_not_called()
  assert not host.running and host._loaded[pin.name] == pin.artifact


async def test_startup_resolution_budget_bounds_an_all_bad_batch(monkeypatch, wheels):
  selections = tuple(participation(f"inkcre/broken-{index}", "1.0.0") for index in range(8))
  host, _ = startup_host(monkeypatch, wheels, selections)
  calls = []

  def install(wheels, constraints, protected):
    calls.append(len(wheels))
    raise extension_main.WheelPlanError("dependency conflict")

  monkeypatch.setattr(extension_main, "plan_wheels", install)
  assert not await host.provision_enabled_distributions()
  assert calls.count(1) == len(selections)
  assert len(calls) <= len(selections) + len(selections) // 2
  assert set(host.startup_install_failures) == {p.name for p in selections}
