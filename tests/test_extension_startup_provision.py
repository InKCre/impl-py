import asyncio
import json
import os
from pathlib import Path
import socket
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
import typing
import uuid

import pytest
from inkcre_extension_runtime_core_py.generated.registry import (
  Distribution,
  NativeReleaseRecord,
  State,
)
from inkcre_extension_runtime_core_py.contracts import InstalledExtensionRecord

from app.business.extension import main as extension_main
from app.business.extension.errors import (
  ExtensionCompatibilityError,
  ExtensionRegistryError,
)
from app.business.extension.main import ExtensionHost
from app.business.extension.state import (
  ExtensionParticipation,
  ExtensionStore,
  InstalledExtension,
  require_enabled_selection,
)


PEER_ID = uuid.UUID("00000000-0000-4000-8000-000000000118")


def release(name: str, version: str) -> NativeReleaseRecord:
  leaf = name.rsplit("/", 1)[-1].replace("-", "_")
  project = f"inkcre-ext-{leaf.replace('_', '-')}"
  module = f"inkcre_ext_{leaf}"
  return NativeReleaseRecord(
    name=name,
    nickname=leaf.title(),
    version=version,
    state=State.published,
    distribution=Distribution.python,
    python={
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
  )


class SelectionStore:
  def __init__(self, *selections: ExtensionParticipation) -> None:
    self.selections = list(selections)

  async def list_participations(self, peer_id: uuid.UUID):
    assert peer_id == PEER_ID
    return tuple(self.selections)

  async def get_participation(self, peer_id: uuid.UUID, name: str):
    assert peer_id == PEER_ID
    return next((row for row in self.selections if row.name == name), None)

  async def get(self, name: str):
    return InstalledExtension(name=name)

  async def get_activation(self, selection: ExtensionParticipation):
    current = await self.get_participation(selection.peer_id, selection.name)
    return await self.get(selection.name), require_enabled_selection(selection, current)

  async def resolve_legacy_python_participation(
    self, peer_id: uuid.UUID, name: str, version: str
  ):
    assert peer_id == PEER_ID
    for index, row in enumerate(self.selections):
      if row.name != name:
        continue
      if (row.distribution, row.version, row.enabled) != (None, version, True):
        raise extension_main.ExtensionStateConflictError(
          f"{name} legacy selection changed before its Python distribution was resolved"
        )
      resolved = row.model_copy(update={"distribution": "python", "config_schema": None})
      self.selections[index] = resolved
      return resolved
    raise extension_main.ExtensionStateConflictError(f"{name} selection disappeared")


class ReleaseReader:
  def __init__(self, releases: dict[tuple[str, str], NativeReleaseRecord]) -> None:
    self.releases = releases
    self.lookups: list[tuple[str, str]] = []

  def get(self, name: str, version: str) -> NativeReleaseRecord:
    self.lookups.append((name, version))
    return self.releases[(name, version)]


class DistributionConsumer:
  def __init__(self) -> None:
    self.downloads: list[tuple[str, str]] = []
    self.download_dirs: list[Path] = []
    self.applications: list[tuple[str, str]] = []
    self.installed: dict[tuple[str, str], typing.Any] = {}
    self.on_download = None
    self.on_apply = None

  def download(self, descriptor, _association, _host_version, wheel_dir: Path) -> Path:
    self.downloads.append((descriptor.name, descriptor.version))
    self.download_dirs.append(wheel_dir)
    if self.on_download is not None:
      self.on_download(descriptor)
    return wheel_dir / f"{descriptor.name.rsplit('/', 1)[-1]}-{descriptor.version}.whl"

  def apply(self, _wheel, descriptor, _association, _host_version):
    key = (descriptor.name, descriptor.version)
    self.applications.append(key)
    acquired = acquired_distribution(descriptor)
    self.installed[key] = acquired
    if self.on_apply is not None:
      self.on_apply(descriptor)
    return acquired


def acquired_distribution(descriptor):
  association = descriptor.python
  return typing.cast(
    typing.Any,
    type(
      "Acquired",
      (),
      {
        "record": type(
          "InstalledRecord",
          (),
          {
            "python": association,
            "host_sdk": type(
              "HostSdk",
              (),
              {"name": "core-py", "version": association.host_sdk_version},
            )(),
          },
        )(),
      },
    )(),
  )


def participation(
  name: str,
  version: str,
  *,
  enabled: bool,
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
def current_peer(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(
    extension_main.PeerManager,
    "get_current_peer_ref",
    staticmethod(lambda: PEER_ID),
  )


@pytest.mark.parametrize("distribution", ["python", None])
def test_startup_provisions_only_enabled_exact_python_selections(
  async_runner,
  monkeypatch: pytest.MonkeyPatch,
  distribution: typing.Literal["python"] | None,
) -> None:
  selected = participation("inkcre/mail", "0.3.3", enabled=True, distribution=distribution)
  disabled = participation("inkcre/rss", "0.2.2", enabled=False)
  resolver = ReleaseReader(
    {
      ("inkcre/mail", "0.3.3"): release("inkcre/mail", "0.3.3"),
    }
  )
  consumer = DistributionConsumer()
  store = SelectionStore(selected, disabled)
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, store),
    release_client=typing.cast(typing.Any, resolver),
    distribution_consumer=typing.cast(typing.Any, consumer),
  )

  def discover(name: str, version: str, _host_version: str):
    return consumer.installed.get((name, version))

  monkeypatch.setattr(extension_main.AcquiredDistribution, "discover", discover)
  assert async_runner.run(host.provision_enabled_distributions()) is True

  assert set(resolver.lookups) == {("inkcre/mail", "0.3.3")}
  assert consumer.downloads == [("inkcre/mail", "0.3.3")]
  assert consumer.applications == [("inkcre/mail", "0.3.3")]
  assert store.selections == [selected, disabled]


@pytest.mark.parametrize("installed_by_selected_repository", [True, False])
def test_installed_github_pin_requires_repository_proof_before_offline_reuse(
  async_runner, monkeypatch: pytest.MonkeyPatch, installed_by_selected_repository: bool
) -> None:
  selected = participation("inkcre/mail", "0.4.0", enabled=True).model_copy(
    update={"source_repository": "https://github.com/InKCre/impl-py"}
  )
  descriptor = release(selected.name, selected.version)
  assert descriptor.python is not None
  record = InstalledExtensionRecord.model_validate(
    {
      "schema_version": 1,
      "name": selected.name,
      "version": selected.version,
      "host_sdk": {"name": "core-py", "version": descriptor.python.host_sdk_version},
      "python": {
        "project": descriptor.python.project,
        "project_version": selected.version,
        "entry_point": descriptor.python.entry_point.model_dump(),
      },
    }
  )
  owner = "InKCre" if installed_by_selected_repository else "other"
  direct_url = {
    "url": (
      f"file:///stage/inkcre-github-release/{owner}/impl-py/"
      "inkcre_ext_mail-0.4.0-py3-none-any.whl"
    ),
    "archive_info": {"hashes": {"sha256": "0" * 64}},
  }
  acquired = typing.cast(
    extension_main.AcquiredDistribution,
    SimpleNamespace(
      record=record,
      distribution=SimpleNamespace(read_text=lambda _: json.dumps(direct_url)),
    ),
  )
  monkeypatch.setattr(extension_main.AcquiredDistribution, "discover", lambda *_: acquired)

  async def unexpected_registry():
    raise AssertionError("a repository-backed pin must not consult the Registry")

  github_lookups = []

  def verify_github(repository, name, version, _directory, *, installed):
    github_lookups.append((repository, name, version))
    assert installed is acquired
    return extension_main.release_from_record(record), None

  monkeypatch.setattr(extension_main, "stage_github_distribution", verify_github)
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, SelectionStore(selected)),
    registry_origin_resolver=unexpected_registry,
  )
  assert async_runner.run(host.provision_enabled_distributions()) is False
  result = async_runner.run(host._acquire(selected))
  assert result.association.project == "inkcre-ext-mail"
  assert result.acquired is acquired
  expected = (selected.source_repository, selected.name, selected.version)
  assert github_lookups == (
    [] if installed_by_selected_repository else [expected, expected]
  )


@pytest.mark.parametrize("change_during", ["download", "apply"])
def test_startup_stops_when_exact_enabled_pin_changes_during_restore(
  async_runner,
  monkeypatch: pytest.MonkeyPatch,
  change_during: typing.Literal["download", "apply"],
) -> None:
  selected = participation("inkcre/mail", "0.3.3", enabled=True)
  replacement = participation("inkcre/mail", "0.3.2", enabled=True)
  store = SelectionStore(selected)
  consumer = DistributionConsumer()
  setattr(
    consumer,
    f"on_{change_during}",
    lambda _descriptor: store.selections.__setitem__(0, replacement),
  )
  resolver = ReleaseReader({("inkcre/mail", "0.3.3"): release("inkcre/mail", "0.3.3")})
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, store),
    release_client=typing.cast(typing.Any, resolver),
    distribution_consumer=typing.cast(typing.Any, consumer),
  )
  monkeypatch.setattr(
    extension_main.AcquiredDistribution,
    "discover",
    lambda name, version, _host_version: consumer.installed.get((name, version)),
  )

  with pytest.raises(extension_main.ExtensionStateConflictError, match="changed"):
    async_runner.run(host.provision_enabled_distributions())

  assert store.selections == [replacement]
  assert consumer.applications == (
    [] if change_during == "download" else [("inkcre/mail", "0.3.3")]
  )


def test_cold_restore_resolves_only_the_exact_enabled_legacy_pin(
  async_runner,
  monkeypatch,
) -> None:
  selected = participation("inkcre/mail", "0.3.3", enabled=True, distribution=None)
  store = SelectionStore(selected)
  resolver = ReleaseReader({("inkcre/mail", "0.3.3"): release("inkcre/mail", "0.3.3")})
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, store),
    release_client=typing.cast(typing.Any, resolver),
    distribution_consumer=typing.cast(typing.Any, DistributionConsumer()),
  )
  started: list[ExtensionParticipation] = []

  async def start(_app, _extension, selection, _installed):
    started.append(selection)
    return SimpleNamespace(phase="starting")

  monkeypatch.setattr(host, "_start", start)
  async_runner.run(host.start_enabled(extension_main.fastapi.FastAPI()))
  assert not host._operations.get("inkcre/mail")

  assert resolver.lookups == [("inkcre/mail", "0.3.3")]
  assert len(started) == 1
  assert (started[0].distribution, started[0].version, started[0].enabled) == (
    "python",
    "0.3.3",
    True,
  )
  assert len(store.selections) == 1
  assert (
    store.selections[0].distribution,
    store.selections[0].version,
    store.selections[0].enabled,
  ) == ("python", "0.3.3", True)


def test_cold_start_keeps_serving_when_one_registry_pin_is_unavailable(
  async_runner, monkeypatch
) -> None:
  unavailable = participation("inkcre/caldav", "0.3.0", enabled=True, distribution=None)
  healthy = participation("inkcre/mail", "0.3.3", enabled=True)
  store = SelectionStore(unavailable, healthy)
  resolver = ReleaseReader({("inkcre/mail", "0.3.3"): release("inkcre/mail", "0.3.3")})
  available_release = resolver.get

  def resolve(name: str, version: str) -> NativeReleaseRecord:
    if name == unavailable.name:
      raise ExtensionRegistryError("Registry returned HTTP 503")
    return available_release(name, version)

  monkeypatch.setattr(resolver, "get", resolve)
  consumer = DistributionConsumer()
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, store),
    release_client=typing.cast(typing.Any, resolver),
    distribution_consumer=typing.cast(typing.Any, consumer),
  )
  monkeypatch.setattr(
    extension_main.AcquiredDistribution,
    "discover",
    lambda name, version, _host_version: consumer.installed.get((name, version)),
  )
  started: list[str] = []

  async def start(_app, _extension, selection, _installed):
    started.append(selection.name)
    return SimpleNamespace(phase="starting")

  monkeypatch.setattr(host, "_start", start)
  async_runner.run(host.provision_enabled_distributions())
  async_runner.run(host.start_enabled(extension_main.fastapi.FastAPI()))
  assert not host._operations.get("inkcre/mail")

  assert consumer.applications == [(healthy.name, healthy.version)]
  assert started == [healthy.name]
  assert store.selections == [unavailable, healthy]


def test_cold_start_prepares_concurrently_and_rechecks_intent_before_ordered_hooks(
  async_runner, monkeypatch
) -> None:
  first = participation("inkcre/accounting", "0.2.1", enabled=True)
  changed = participation("inkcre/caldav", "0.7.0", enabled=True)
  last = participation("inkcre/mail", "0.8.2", enabled=True)
  store = SelectionStore(first, changed, last)
  ready = asyncio.Event()
  resolver = ReleaseReader({})
  calls = []

  async def registry_origin():
    calls.append("registry")
    return "https://registry.example"

  host = ExtensionHost(
    store=typing.cast(ExtensionStore, store),
    release_client=typing.cast(typing.Any, resolver),
    registry_origin_resolver=registry_origin,
  )

  async def acquire(pin, *, registry):
    assert registry[0] is resolver
    if pin == first:
      # The last pin must be able to prepare while the first is still waiting.
      await asyncio.wait_for(ready.wait(), 2)
    if pin == last:
      store.selections[1] = changed.model_copy(update={"enabled": False})
      ready.set()
    return pin.name

  async def start(_app, _extension, pin, installed):
    assert installed == pin.name
    calls.append(pin.name)
    return SimpleNamespace(phase="starting")

  monkeypatch.setattr(host, "_acquire", acquire)
  monkeypatch.setattr(host, "_start", start)
  async_runner.run(host.start_enabled(extension_main.fastapi.FastAPI()))

  assert calls == ["registry", first.name, last.name]
  assert isinstance(host._operations[changed.name], extension_main.Failure)


def test_startup_rejects_enabled_module_federation_without_mutation(async_runner) -> None:
  selected = participation(
    "inkcre/mail", "0.3.3", enabled=True, distribution="module_federation"
  )
  store = SelectionStore(selected)
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, store),
    release_client=typing.cast(typing.Any, ReleaseReader({})),
    distribution_consumer=typing.cast(typing.Any, DistributionConsumer()),
  )

  with pytest.raises(ExtensionCompatibilityError, match="module_federation"):
    async_runner.run(host.provision_enabled_distributions())

  assert store.selections == [selected]


def test_startup_downloads_multiple_pins_into_isolated_directories(
  async_runner, monkeypatch
):
  mail = participation("inkcre/mail", "0.3.3", enabled=True)
  rss = participation("inkcre/rss", "0.2.2", enabled=True)
  resolver = ReleaseReader(
    {
      ("inkcre/mail", "0.3.3"): release("inkcre/mail", "0.3.3"),
      ("inkcre/rss", "0.2.2"): release("inkcre/rss", "0.2.2"),
    }
  )
  consumer = DistributionConsumer()
  downloads = threading.Barrier(2, timeout=5)
  consumer.on_download = lambda _release: downloads.wait()
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, SelectionStore(mail, rss)),
    release_client=typing.cast(typing.Any, resolver),
    distribution_consumer=typing.cast(typing.Any, consumer),
  )
  monkeypatch.setattr(
    extension_main.AcquiredDistribution,
    "discover",
    lambda name, version, _host_version: consumer.installed.get((name, version)),
  )

  async_runner.run(host.provision_enabled_distributions())

  assert sorted(consumer.downloads) == [
    ("inkcre/mail", "0.3.3"),
    ("inkcre/rss", "0.2.2"),
  ]
  assert len(set(consumer.download_dirs)) == 2
  assert consumer.applications == sorted(consumer.downloads)


@pytest.mark.parametrize(
  ("rejected", "partial_write"),
  [(None, False), ("inkcre/mail", False), ("inkcre/rss", False), ("inkcre/rss", True)],
)
def test_default_startup_applies_or_isolates_staged_wheels(
  async_runner, monkeypatch, rejected, partial_write
) -> None:
  selections = (
    participation("inkcre/mail", "0.3.3", enabled=True),
    participation("inkcre/rss", "0.2.2", enabled=True),
    participation("inkcre/caldav", "0.3.0", enabled=True),
  )
  resolver = ReleaseReader(
    {(pin.name, pin.version): release(pin.name, pin.version) for pin in selections}
  )
  consumer = DistributionConsumer()
  existing = selections[-1]
  consumer.installed[existing.name, existing.version] = acquired_distribution(
    resolver.releases[existing.name, existing.version]
  )
  host = ExtensionHost(
    store=typing.cast(ExtensionStore, SelectionStore(*selections)),
    release_client=typing.cast(typing.Any, resolver),
  )

  async def registry():
    return resolver, consumer

  monkeypatch.setattr(host, "_operation_consumers", registry)
  monkeypatch.setattr(
    extension_main.AcquiredDistribution,
    "discover",
    lambda name, version, _host: consumer.installed.get((name, version)),
  )
  monkeypatch.setattr(
    ExtensionHost,
    "_environment_package_versions",
    staticmethod(lambda: {"requests": "2.34.0", "inkcre-ext-mail": "0.3.2"}),
  )
  calls = []
  reason = "pip exited with status 1"
  successful_writes = []

  def install(wheels, constraints, protected):
    calls.append(tuple(path.name for path in wheels))
    assert "requests===2.34.0\n" in constraints.read_text()
    assert "requests" in protected
    pins = [
      pin
      for pin in selections
      if f"{pin.name.split('/')[-1]}-{pin.version}.whl" in calls[-1]
    ]
    fails = rejected in {pin.name for pin in pins}
    if fails and not partial_write:
      raise extension_main.StartupWheelPlanError(reason)
    for pin in pins:
      if pin.name == rejected:
        raise extension_main.StartupWheelInstallError(reason)
      if (pin.name, pin.version) not in consumer.installed:
        successful_writes.append(pin.name)
        consumer.installed[pin.name, pin.version] = acquired_distribution(
          resolver.releases[pin.name, pin.version]
        )

  monkeypatch.setattr(extension_main, "apply_startup_wheels", install)
  milestones = []
  assert (
    async_runner.run(
      host.provision_enabled_distributions(on_progress=lambda: milestones.append(True))
    )
    is True
  )
  assert len(milestones) == len(selections) + (2 if rejected else 1)
  assert calls == [
    ("mail-0.3.3.whl", "rss-0.2.2.whl"),
    *([("mail-0.3.3.whl",), ("rss-0.2.2.whl",)] if rejected else []),
  ]
  assert consumer.applications == []
  assert successful_writes == [pin.name for pin in selections[:-1] if pin.name != rejected]

  started = []

  async def start(_app, _extension, selection, _installed):
    started.append(selection.name)
    return SimpleNamespace(phase="starting")

  monkeypatch.setattr(host, "_start", start)
  completed = []
  async_runner.run(
    host.start_enabled(
      extension_main.fastapi.FastAPI(),
      on_extension_completed=lambda: completed.append(len(started)),
    )
  )
  assert len(completed) == len(selections)
  assert started == [pin.name for pin in selections if pin.name != rejected]
  if rejected:
    assert host._operations[rejected] == extension_main.Failure("install", reason)
  else:
    assert async_runner.run(host.provision_enabled_distributions()) is False
  assert not host.startup_install_failures


@pytest.mark.parametrize("schema_value, writes", [(True, False), (1, True)])
def test_restored_schema_compares_json_types_and_ignores_key_order(
  async_runner, schema_value, writes
):
  pin = participation("inkcre/mail", "0.3.3", enabled=True).model_copy(
    update={"config_schema": {"enum": [True], "title": "Options"}}
  )
  new_schema = {"title": "Options", "enum": [schema_value]}
  save = AsyncMock(return_value=pin.model_copy(update={"config_schema": new_schema}))
  store = typing.cast(
    ExtensionStore, SimpleNamespace(update_participation_config_schema=save)
  )
  model = extension_main._ActiveExtensionModel(pin.name, {}, store, pin)
  async_runner.run(model.update_config_schema_async(new_schema))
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


def test_environment_application_rejects_core_runtime_or_base_downgrade(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  snapshots = iter(
    [
      {
        "inkcre-core": "0.7.2",
        "inkcre-extension-runtime-core-py": "0.2.0",
        "fastapi": "0.139.2",
      },
      {
        "inkcre-core": "0.7.2",
        "inkcre-extension-runtime-core-py": "0.1.5",
        "fastapi": "0.139.2",
        "inkcre-ext-mail": "0.3.3",
      },
    ]
  )
  monkeypatch.setattr(
    ExtensionHost,
    "_environment_package_versions",
    classmethod(lambda _cls: next(snapshots)),
  )

  with pytest.raises(ExtensionCompatibilityError, match="inkcre-extension-runtime-core-py"):
    ExtensionHost._assert_environment_packages_preserved(
      ExtensionHost._environment_package_versions(), "inkcre-ext-mail"
    )


@pytest.mark.parametrize("code", [0, 20, 1, -15])
def test_prepare_restarts_only_after_a_successful_write(async_runner, monkeypatch, code):
  from unittest.mock import Mock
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
  monkeypatch.setattr(run, "CORE", SimpleNamespace(engine=engine))
  monkeypatch.setattr(run, "request_process_restart", restart)
  monkeypatch.setattr(run, "RUNTIME_STATUS", RuntimeStatus())
  app = extension_main.fastapi.FastAPI()
  app.state.prepare_extensions = True
  async_runner.run(run.bootstrap_when_database_is_ready(app))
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


def test_disabled_reader_requires_saved_data_exact_selection_and_local_ownership(
  async_runner, monkeypatch, tmp_path
):
  from unittest.mock import AsyncMock, MagicMock

  pin = participation("inkcre/github", "0.3.2", enabled=False).model_copy(
    update={"config_schema": {"type": "object"}}
  )
  store = SelectionStore(pin)
  host = ExtensionHost(store=typing.cast(ExtensionStore, store))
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
  monkeypatch.setattr(host, "_discover", discover)
  modules = MagicMock(spec=extension_main.DistributionModules)
  modules.package_name = "extensions.github"
  monkeypatch.setattr(extension_main, "DistributionModules", lambda _: modules)
  spec = SimpleNamespace(origin=tmp_path / "shadow.py")
  monkeypatch.setattr(extension_main.importlib.util, "find_spec", lambda _: spec)

  async def scenario():
    await host._restore_reader(pin)
    block_query.assert_awaited_once_with("extensions.github.")
    block_query.return_value = True
    await host._restore_reader(pin.model_copy(update={"version": "9.9.9"}))
    await host._restore_reader(
      pin.model_copy(update={"source_repository": "https://github.com/other/repo"})
    )
    discover.assert_not_awaited()
    with pytest.raises(ExtensionCompatibilityError, match="shadowed"):
      await host._restore_reader(pin)
    modules.load.assert_not_called()
    spec.origin = tmp_path / "owned.py"
    await host._restore_reader(pin)
    extension = modules.load.return_value
    extension.load_decoders.assert_called_once_with()
    extension.on_start_async.assert_not_called()
    assert not host.running and host._loaded[pin.name] == pin.artifact

  async_runner.run(scenario())


def test_startup_resolution_budget_bounds_an_all_bad_batch(monkeypatch, tmp_path):
  selections = tuple(
    participation(f"inkcre/broken-{index}", "1.0.0", enabled=True) for index in range(8)
  )
  host = ExtensionHost(store=typing.cast(ExtensionStore, SelectionStore(*selections)))
  consumer = typing.cast(extension_main.DistributionConsumer, DistributionConsumer())
  staged = []
  for index, pin in enumerate(selections):
    descriptor = release(pin.name, pin.version)
    association = extension_main.require_python_association(descriptor)
    staged.append(
      (
        pin,
        extension_main.Staged(descriptor, association, consumer, tmp_path / f"{index}.whl"),
      )
    )
  calls = []

  def install(wheels, constraints, protected):
    calls.append(len(wheels))
    raise extension_main.StartupWheelPlanError("dependency conflict")

  monkeypatch.setattr(host, "_environment_package_versions", lambda: {})
  monkeypatch.setattr(extension_main, "apply_startup_wheels", install)
  assert host._apply_startup_batch(tuple(staged), tmp_path, lambda: None) == (set(), False)
  assert calls.count(1) == len(staged)
  assert len(calls) <= len(staged) + len(staged) // 2
  assert set(host.startup_install_failures) == {p.name for p in selections}
