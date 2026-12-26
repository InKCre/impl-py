from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from collections.abc import Generator
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
from types import EllipsisType
import typing

import fastapi
from inkcre_extension_runtime_core_py import EmptyConfig, EmptyState
from inkcre_extension_runtime_core_py import ExtensionBase as RuntimeExtensionBase
import pydantic
from packaging.utils import canonicalize_name
from typing_extensions import TypeVar

from inkcre_core.business.peer import PeerManager
from inkcre_core.business.peer.delegation import PeerCall
from inkcre_core.configuration import declared_models
from inkcre_core.context import current_core
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.extension import (
  DisableExtensionCommand,
  EnableExtensionCommand,
  ExtensionPeerStatus,
  ExtensionPeerStatusRow,
  ExtensionManagementCommand,
  ExtensionStatusCommand,
  PatchExtensionConfigCommand,
  SelectExtensionCommand,
  UnselectExtensionCommand,
)
from inkcre_core.schemas.peer import CapabilityID, PeerProtocolResponse, PeerRef
from app.business.peer.routes import peer_inbounds
from app.business.extension_program.contract import ExtensionProgram
from app.settings import settings
from app.version import CORE_VERSION
from app.runtime import request_process_restart
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from .distribution import (
  AcquiredDistribution,
  DistributionConsumer,
  DistributionModules,
  PipDistributionConsumer,
  StartupWheelInstallError,
  StartupWheelPlanError,
  apply_startup_wheels,
)
from .config import resolve_extension_registry_origin
from .errors import (
  ExtensionAcquisitionError,
  ExtensionCompatibilityError,
  ExtensionEnvironmentApplicationRequiredError,
  ExtensionHostError,
  ExtensionNotInstalledError,
  ExtensionRegistryError,
  ExtensionRestartRequiredError,
  ExtensionRuntimeError,
  ExtensionStateConflictError,
)
from .github_release import (
  installed_from_repository,
  release_from_record,
  stage_github_distribution,
)
from .release import (
  ExtensionReleaseDescriptor,
  PythonReleaseDescriptor,
  RegistryReleaseClient,
  ReleaseState,
  ReleaseResolver,
  require_python_association,
  validate_coordinate,
)
from .runtime import (
  ExtensionPublication,
  PublicHTTPRoute,
  ExtensionRuntimeClaim,
  ExtensionRuntimeClaimConflictError,
)
from .state import (
  ExtensionParticipation,
  ExtensionStore,
  InstalledExtension,
  ExtensionStateService,
  StateMutation,
  ConfigStateMutation,
  require_enabled_selection,
)


LOGGER = DiagnosticLogger(f"inkcre.{__name__}")
EXTENSION_MANAGEMENT_CAPABILITY = "core.extension.management.v2"
_STARTUP_PREPARATION_CONCURRENCY = 4
_startup_timings: ContextVar[dict[str, float] | None] = ContextVar(
  "extension_startup_timings", default=None
)


@contextlib.contextmanager
def _startup_step(step: str) -> Generator[None, None, None]:
  timings = _startup_timings.get()
  if timings is None:
    yield
    return
  started = time.perf_counter()
  try:
    yield
  finally:
    timings[step] = timings.get(step, 0) + time.perf_counter() - started


# Only audited decoder hooks can run without activating their distribution.
# A Block's resolver string never supplies an import path.
_REVIEWED_READERS = {
  "inkcre/bilibili": "0.1.0",
  "inkcre/caldav": "0.5.1",
  "inkcre/github": "0.3.2",
  "inkcre/learn-english": "0.2.1",
  "inkcre/local-files": "0.3.0",
  "inkcre/mail": "0.4.0",
  "inkcre/memos": "0.4.1",
  "inkcre/rss": "0.3.0",
  "inkcre/telegram": "0.4.0",
  "inkcre/twitter": "0.8.0",
}


class ExtensionDelegationError(RuntimeError):
  """The selected Peer returned an error or an invalid management response."""

  def __init__(
    self,
    detail: JSONValue,
    *,
    status_code: int | None = None,
    retry_after: str | None = None,
  ) -> None:
    super().__init__(detail)
    self.detail = detail
    self.status_code = status_code
    self.retry_after = retry_after


def _management_error(response: PeerProtocolResponse) -> ExtensionDelegationError | None:
  match response.status, response.body:
    case (404 | 409 | 422 | 503) as status, {"detail": detail}:
      retry = response.headers.get("retry-after", ()) if status == 503 else ()
      return ExtensionDelegationError(
        detail, status_code=status, retry_after=next(iter(retry), None)
      )
  return None


ConfigT = TypeVar("ConfigT", bound=pydantic.BaseModel)
StateT = TypeVar("StateT", bound=pydantic.BaseModel, default=EmptyState)


class _BoundConfig:
  """The legacy class attribute reads the same configuration as the runtime."""

  def __get__[T: pydantic.BaseModel, S: pydantic.BaseModel](
    self, instance: object, owner: type[ExtensionBase[T, S]]
  ) -> T:
    return owner.get_config()


class ExtensionBase(RuntimeExtensionBase[ConfigT, StateT], ext_id="_facade"):
  """Use ExtensionBase[Config] or ExtensionBase[Config, State] for typed extensions."""

  config = _BoundConfig()
  route_inbounds = staticmethod(peer_inbounds)

  def __init_subclass__(
    cls,
    ext_id: str,
    config_cls: type[ConfigT] | None = None,
    state_cls: type[StateT] | None = None,
    **kwargs: typing.Any,
  ) -> None:
    config, state = typing.cast(
      tuple[type[ConfigT], type[StateT]],
      declared_models(cls, ExtensionBase) or (EmptyConfig, EmptyState),
    )
    super().__init_subclass__(
      ext_id=ext_id, config_cls=config_cls or config, state_cls=state_cls or state, **kwargs
    )

  # Remove this bridge once Core pins a Runtime wheel with route_inbounds.
  if not hasattr(RuntimeExtensionBase, "published_peer_capabilities"):

    @classmethod
    @contextlib.contextmanager
    def _publication_scope(cls, app: fastapi.FastAPI) -> Generator[ExtensionPublication]:
      with super()._publication_scope(app) as publication:
        for inbound in cls.route_inbounds(publication.routes):
          if PeerManager.register_inbound(inbound):
            publication.peer_inbounds += (inbound.capability,)
        yield publication

    @classmethod
    def published_peer_capabilities(cls) -> tuple[CapabilityID, ...]:
      if not cls.runtime_active():
        return ()
      return cls.__dict__["__runtime_publication__"].peer_inbounds

  @classmethod
  def python_program(cls) -> ExtensionProgram | None:
    """Describe functions that a host may expose while this extension is active."""
    return None

  @classmethod
  async def on_start_async(cls, app: fastapi.FastAPI) -> None:
    cls.get_config()
    await super().on_start_async(app)

  @classmethod
  def validate_config(cls, config: dict[str, object]) -> ConfigT:
    return _config_model(cls).model_validate(config)


def _config_model(cls: type[ExtensionBase[ConfigT, StateT]]) -> type[ConfigT]:
  # The Runtime sets this generic class attribute in __init_subclass__.
  return cls.__configcls__  # pyrefly: ignore[missing-attribute]


@dataclass
class _ActiveExtensionModel:
  """Bind the Core store to the Runtime's rich active-record interface."""

  name: str
  config: dict[str, typing.Any]
  store: ExtensionStore
  selection: ExtensionParticipation

  async def update_config_async(
    self, config: dict[str, typing.Any]
  ) -> _ActiveExtensionModel:
    persisted = await self.store.update_config(self.name, config)
    self.config = dict(persisted.config)
    return self

  async def update_config_schema_async(
    self, schema: dict[str, typing.Any]
  ) -> _ActiveExtensionModel:
    if json.dumps(self.selection.config_schema, sort_keys=True) != json.dumps(
      schema, sort_keys=True
    ):
      with _startup_step("schema"):
        self.selection = await self.store.update_participation_config_schema(
          self.selection, schema
        )
    return self

  async def read_state_async(self) -> dict[str, typing.Any]:
    return await self.store.read_state(self.name)

  async def mutate_state_async(
    self,
    transform: StateMutation,
  ) -> dict[str, typing.Any]:
    return await self.store.mutate_state(self.name, transform)

  async def mutate_config_and_state_async(
    self,
    transform: ConfigStateMutation,
  ) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
    result = await self.store.mutate_config_and_state(self.name, transform)
    self.config = dict(result[0])
    return result


@dataclass
class RunningExtension:
  model: _ActiveExtensionModel
  association: PythonReleaseDescriptor
  extension_class: type[ExtensionBase]
  claim: ExtensionRuntimeClaim

  phase: typing.Literal["starting", "active", "draining", "stopping"] = "starting"
  users: set[asyncio.Task[object]] = field(default_factory=set)
  idle: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class Installed:
  release: ExtensionReleaseDescriptor
  association: PythonReleaseDescriptor
  acquired: AcquiredDistribution


@dataclass(frozen=True)
class Staged:
  release: ExtensionReleaseDescriptor
  association: PythonReleaseDescriptor
  consumer: DistributionConsumer
  wheel: Path


@dataclass(frozen=True)
class Failure:
  stage: typing.Literal["install", "activate"]
  message: str


type Operation = typing.Literal["downloading", "applying", "restarting"] | Failure


class ExtensionHost:
  """Core’s Python-only runtime over shared identities and Peer selections."""

  peer_call = PeerCall(
    EXTENSION_MANAGEMENT_CAPABILITY,
    "Extension management",
    ExtensionDelegationError,
    decode_error=_management_error,
  )

  def __init__(
    self,
    *,
    store: ExtensionStore | None = None,
    release_client: ReleaseResolver | None = None,
    distribution_consumer: DistributionConsumer | None = None,
    registry_origin_resolver: typing.Callable[[], typing.Awaitable[str]] | None = None,
  ) -> None:
    self.store = store or ExtensionStateService()
    self.release_client = release_client
    self.distribution_consumer = distribution_consumer
    self.registry_origin_resolver = (
      registry_origin_resolver or resolve_extension_registry_origin
    )
    self.running: dict[str, RunningExtension] = {}
    self.fastapi_app: fastapi.FastAPI | None = None
    self._loaded: dict[str, tuple[str, str | None]] = {}
    self._runtime_lock = asyncio.Lock()
    self._operations: dict[str, Operation] = {}
    self.startup_install_failures: dict[str, tuple[str, str]] = {}
    self._environment_application_pending = False
    self.pause_peer_execution: typing.Callable[[], typing.Awaitable[None]] | None = None

  @contextlib.contextmanager
  def _admit(self, owner: type) -> Generator[bool]:
    """Reserve this exact instance from before claim until work has finished."""
    root, _, module = owner.__module__.partition(".")
    if root != "extensions":
      yield True
      return
    package = module.partition(".")[0]
    running = next(
      (r for r in self.running.values() if r.association.entry_point.name == package), None
    )
    try:
      task = asyncio.current_task()
    except RuntimeError:  # Synchronous discovery outside the event loop.
      task = None
    if task is None:
      yield running is not None and running.phase == "active"
      return
    # A task admitted before draining may still resolve its cached Source.
    if running is None or running.phase != "active" or task in running.users:
      yield running is not None and task in running.users
      return
    running.users.add(task)
    running.idle.clear()
    try:
      yield True
    finally:
      running.users.remove(task)
      if not running.users:
        running.idle.set()

  def _require_available(self, name: str) -> None:
    if self._environment_application_pending:
      raise ExtensionStateConflictError(
        "The Peer is paused while its Python environment is being applied"
      )
    running = self.running.get(name)
    if running is not None and running.phase != "active":
      raise ExtensionStateConflictError(f"{name} is stopping")

  async def list(self) -> tuple[InstalledExtension, ...]:
    return await self.store.list()

  async def get(self, name: str) -> InstalledExtension:
    validate_coordinate(name)
    state = await self.store.get(name)
    if state is None:
      raise ExtensionNotInstalledError(f"{name} is not installed")
    return state

  async def status(
    self,
    peer_id: PeerRef,
    extension: str | None = None,
    *,
    startup: bool = False,
  ) -> ExtensionPeerStatus:
    if extension is not None:
      validate_coordinate(extension)
    shared, _ = await self.store.peer_extensions(peer_id, name=extension)
    supported = ("python",)
    rows = []
    for name, _, selected in shared:
      loaded = self._loaded.get(name)
      attempt = self._operations.get(name)
      if isinstance(attempt, Failure):
        operation = "failed" if attempt.stage == "install" else None
        error = attempt.message
      else:
        operation, error = attempt, None
      restart_required = operation in {"applying", "restarting"} or (
        operation == "failed" and self._environment_application_pending
      )
      if selected is None:
        distribution = version = repository = schema = None
        enabled = False
      else:
        distribution, version, repository = selected.identity
        schema, enabled = selected.config_schema, selected.enabled
        if distribution == "python" and not restart_required and not startup:
          try:
            different = loaded not in (None, selected.artifact)
            restart_required = different or await self._discover(selected) is None
          except Exception as failure:
            error = error or str(failure)
      rows.append(
        ExtensionPeerStatusRow(
          name=name,
          peer_id=peer_id,
          distribution=distribution,
          version=version,
          source_repository=repository,
          enabled=enabled,
          config_schema=schema,
          supported_distributions=supported,
          loaded_version=loaded[0] if loaded else None,
          running=name in self.running,
          restart_required=restart_required,
          operation=operation,
          error=error,
        )
      )
    return ExtensionPeerStatus(
      peer_id=peer_id,
      supported_distributions=supported,
      extensions=tuple(rows),
    )

  async def manage(
    self,
    command: ExtensionManagementCommand,
    *,
    route_to_peer: PeerRef,
  ) -> ExtensionPeerStatus:
    if route_to_peer == PeerManager.get_current_peer_ref():
      return await self.manage_local(command)
    return await self.peer_call.result(
      route_to_peer,
      command.model_dump(mode="json", exclude_unset=True),
      ExtensionPeerStatus,
    )

  async def manage_local(self, command: ExtensionManagementCommand) -> ExtensionPeerStatus:
    peer_id = PeerManager.get_current_peer_ref()
    if isinstance(command, ExtensionStatusCommand):
      return await self.status(peer_id, command.extension)
    if isinstance(command, SelectExtensionCommand):
      await self.select(
        command.extension,
        command.distribution,
        command.version,
        peer_id=peer_id,
        source_repository=(
          command.source_repository
          if "source_repository" in command.model_fields_set
          else ...
        ),
      )
    elif isinstance(command, EnableExtensionCommand):
      await self.enable(command.extension, peer_id=peer_id)
    elif isinstance(command, DisableExtensionCommand):
      await self.disable(command.extension, peer_id=peer_id)
    elif isinstance(command, UnselectExtensionCommand):
      await self.unselect(command.extension, peer_id=peer_id)
    elif isinstance(command, PatchExtensionConfigCommand):
      await self.patch_config(command.extension, command.patch, peer_id=peer_id)
    else:
      typing.assert_never(command)
    return await self.status(peer_id, command.extension)

  def _resolve(
    self,
    name: str,
    version: str,
    *,
    allow_yanked: bool,
    release_client: ReleaseResolver,
  ) -> ExtensionReleaseDescriptor:
    release = release_client.get(name, version)
    if release.state is ReleaseState.yanked and allow_yanked:
      LOGGER.warning("Using yanked exact Release %s@%s", name, version)
    elif release.state is not ReleaseState.published:
      raise ExtensionCompatibilityError(
        f"{name}@{version} is not available for this operation"
      )
    return release

  async def select(
    self,
    name: str,
    distribution: str,
    version: str,
    *,
    peer_id: PeerRef,
    source_repository: str | None | EllipsisType = ...,
  ) -> ExtensionParticipation:
    async with self._runtime_lock:
      self._require_available(name)
      validate_coordinate(name, version)
      if distribution != "python":
        raise ExtensionCompatibilityError(
          "This Core Peer supports only Python Extension distributions"
        )
      current = await self.store.get_participation(peer_id, name)
      if isinstance(source_repository, EllipsisType):
        source_repository = current.source_repository if current is not None else None
      if (
        current
        and current.enabled
        and current.identity != (distribution, version, source_repository)
      ):
        raise ExtensionStateConflictError(
          f"Cannot change {name} selection while it is enabled on this Peer"
        )
      restart_required = self._loaded.get(name) not in (None, (version, source_repository))
      pin = ExtensionParticipation(
        name=name,
        peer_id=peer_id,
        distribution=distribution,
        version=version,
        enabled=False,
        source_repository=source_repository,
      )
      applied = False
      try:
        with tempfile.TemporaryDirectory(prefix="inkcre-extension-wheel-") as directory:
          prepared = await self._prepare_python(pin, Path(directory), restore=False)
          if isinstance(prepared, Staged):
            assert self.pause_peer_execution is not None
            self._environment_application_pending = True
            self._operations[name] = "applying"
            await self.pause_peer_execution()
            await asyncio.to_thread(self._apply, prepared)
            applied = True
        selected = await self.store.select_participation(pin, prepared.release.nickname)
      except (Exception, asyncio.CancelledError) as error:
        self._operations[name] = Failure("install", str(error) or "Selection cancelled")
        if applied:
          request_process_restart()
        if (
          isinstance(error, asyncio.CancelledError)
          or not self._environment_application_pending
        ):
          raise
        reason = (
          "could not save the selection; restarting"
          if applied
          else "the Peer remains paused"
        )
        raise ExtensionEnvironmentApplicationRequiredError(
          f"Applying {name}@{version} failed; {reason}: {error}"
        ) from error
      if applied or restart_required:
        self._environment_application_pending = True
        self._operations[name] = "restarting"
        request_process_restart()
      else:
        self._operations.pop(name, None)
      return selected

  def _apply(self, staged: Staged) -> None:
    before = self._environment_package_versions()
    acquired = staged.consumer.apply(
      staged.wheel, staged.release, staged.association, CORE_VERSION
    )
    self._assert_environment_packages_preserved(before, staged.association.project)
    self._validate_installed_association(acquired, staged.association)

  @staticmethod
  def _environment_package_versions() -> dict[str, str]:
    return {
      canonicalize_name(name): distribution.version
      for distribution in importlib.metadata.distributions()
      if (name := distribution.metadata.get("Name"))
    }

  @classmethod
  def _assert_environment_packages_preserved(
    cls,
    before: dict[str, str],
    *allowed_projects: str,
  ) -> None:
    after = cls._environment_package_versions()
    allowed = {canonicalize_name(project) for project in allowed_projects}
    changed = sorted(
      name
      for name, version in before.items()
      if name not in allowed and after.get(name) != version
    )
    if changed:
      raise ExtensionCompatibilityError(
        "Applying an Extension changed existing Peer environment distributions: "
        + ", ".join(changed)
      )

  @staticmethod
  def _validate_installed_association(
    acquired: AcquiredDistribution,
    association: PythonReleaseDescriptor,
  ) -> None:
    record = acquired.record
    if (
      canonicalize_name(record.python.project) != canonicalize_name(association.project)
      or record.python.entry_point.model_dump() != association.entry_point.model_dump()
      or (record.host_sdk.name, record.host_sdk.version)
      != (association.host_sdk, association.host_sdk_version)
    ):
      raise ExtensionCompatibilityError(
        "Installed Distribution differs from the exact Release association"
      )

  async def uninstall(self, name: str, *, peer_id: PeerRef) -> None:
    await self.unselect(name, peer_id=peer_id)
    with contextlib.suppress(ExtensionStateConflictError):
      await self.store.uninstall(name)

  async def unselect(self, name: str, *, peer_id: PeerRef) -> None:
    validate_coordinate(name)
    async with self._runtime_lock:
      self._require_available(name)
      if name in self.running:
        raise ExtensionStateConflictError(f"Cannot remove running Extension {name}")
      await self.store.remove_participation(peer_id, name)

  async def patch_config(
    self, name: str, patch: dict[str, typing.Any], *, peer_id: PeerRef
  ) -> InstalledExtension:
    return await self.update_config(name, patch, peer_id=peer_id, patch=True)

  async def update_config(
    self, name: str, config: dict[str, typing.Any], *, peer_id: PeerRef, patch: bool = False
  ) -> InstalledExtension:
    validate_coordinate(name)
    async with self._runtime_lock:
      self._require_available(name)
      running = self.running.get(name)
      persisted = await self.store.update_config(
        name,
        config,
        peer_id=peer_id,
        patch=patch,
        active=(running.model.selection, _config_model(running.extension_class))
        if running is not None
        else None,
      )
      if running is not None:
        running.model.config = dict(persisted.config)
      return persisted

  async def _operation_consumers(
    self,
  ) -> tuple[ReleaseResolver, DistributionConsumer]:
    if self.release_client is not None and self.distribution_consumer is not None:
      return self.release_client, self.distribution_consumer
    origin = await self.registry_origin_resolver()
    release_client = self.release_client or RegistryReleaseClient(
      origin, settings.extension_registry_timeout_seconds
    )
    consumer = self.distribution_consumer or PipDistributionConsumer(origin)
    return release_client, consumer

  @staticmethod
  async def _discover(pin: ExtensionParticipation) -> AcquiredDistribution | None:
    return await asyncio.to_thread(
      AcquiredDistribution.discover, pin.name, pin.version, CORE_VERSION
    )

  async def _prepare_python(
    self,
    pin: ExtensionParticipation,
    wheel_dir: Path | None,
    *,
    restore: bool,
    registry: tuple[ReleaseResolver, DistributionConsumer] | None = None,
  ) -> Installed | Staged:
    name, version, source_repository = pin.name, pin.version, pin.source_repository
    with _startup_step("discover"):
      installed = await self._discover(pin)
    if installed is None and wheel_dir is None:
      raise ExtensionEnvironmentApplicationRequiredError(
        f"{name}@{version} is selected but absent from this Peer’s Python environment"
      )
    if not restore and installed is None:
      if self.pause_peer_execution is None:
        raise ExtensionEnvironmentApplicationRequiredError(
          f"{name}@{version} must be applied while the Peer is paused; "
          "the process restart lifecycle is unavailable"
        )
      self._operations[name] = "downloading"
    wheel = None
    if source_repository is not None:
      consumer = self.distribution_consumer or PipDistributionConsumer(source_repository)
      if restore and installed and installed_from_repository(installed, source_repository):
        release = release_from_record(installed.record)
      else:
        release, wheel = await asyncio.to_thread(
          stage_github_distribution,
          source_repository,
          name,
          version,
          wheel_dir,
          installed=installed,
        )
    else:
      with _startup_step("registry_config"):
        release_client, consumer = registry or await self._operation_consumers()
      with _startup_step("registry_release"):
        release = await asyncio.to_thread(
          self._resolve, name, version, allow_yanked=restore, release_client=release_client
        )
    association = require_python_association(release)
    if installed is None and source_repository is None:
      assert wheel_dir is not None
      wheel = await asyncio.to_thread(
        consumer.download, release, association, CORE_VERSION, wheel_dir
      )
    if wheel is not None:
      return Staged(release, association, consumer, wheel)
    assert installed is not None
    self._validate_installed_association(installed, association)
    return Installed(release, association, installed)

  async def provision_enabled_distributions(
    self, *, on_progress: typing.Callable[[], None] = lambda: None
  ) -> bool:
    """Apply missing exact enabled Python pins before this process starts serving."""
    self.startup_install_failures.clear()
    peer_id = PeerManager.get_current_peer_ref()
    selections = tuple(
      row for row in await self.store.list_participations(peer_id) if row.enabled
    )
    if not selections:
      return False
    for pin in selections:
      if pin.distribution not in (None, "python"):
        raise ExtensionCompatibilityError(
          f"Cannot restore {pin.name}@{pin.version} ({pin.distribution})"
        )

    registry = (
      await self._operation_consumers()
      if any(row.source_repository is None for row in selections)
      else None
    )

    with tempfile.TemporaryDirectory(prefix="inkcre-enabled-extensions-") as directory:
      wheel_dir = Path(directory)
      slots = asyncio.Semaphore(_STARTUP_PREPARATION_CONCURRENCY)

      async def prepare(
        index: int, selection: ExtensionParticipation
      ) -> Installed | Staged | None:
        selection_wheel_dir = wheel_dir / str(index)
        selection_wheel_dir.mkdir()
        async with slots:
          try:
            return await self._prepare_python(
              selection, selection_wheel_dir, restore=True, registry=registry
            )
          except (ExtensionAcquisitionError, ExtensionRegistryError) as error:
            LOGGER.warning(
              "Could not prepare enabled Extension %s@%s: %s",
              selection.name,
              selection.version,
              error,
            )
            return None
          finally:
            on_progress()

      started = time.monotonic()
      prepared = await asyncio.gather(
        *(prepare(index, selection) for index, selection in enumerate(selections)),
        return_exceptions=True,
      )
      for result in prepared:
        if isinstance(result, BaseException):
          raise result
      staged = tuple(
        (selection, result)
        for selection, result in zip(selections, prepared, strict=True)
        if isinstance(result, Staged)
      )
      LOGGER.info(
        "Prepared %d missing Extension distributions out of %d enabled in %.2fs",
        len(staged),
        len(selections),
        time.monotonic() - started,
      )
      await self._require_startup_selections(peer_id, selections)
      if not staged:
        return False

      started = time.monotonic()
      write_failed = False
      if self.distribution_consumer is None:
        applied, write_failed = await asyncio.to_thread(
          self._apply_startup_batch, staged, wheel_dir, on_progress
        )
      else:
        for selection, result in staged:
          await self._require_enabled(selection)
          await asyncio.to_thread(self._apply, result)
          await self._require_enabled(selection)
          on_progress()
        applied = {selection.name for selection, _ in staged}
      await self._require_startup_selections(peer_id, selections)

      for selection, result in zip(selections, prepared, strict=True):
        if not isinstance(result, Installed) and selection.name not in applied:
          continue
        assert isinstance(result, (Installed, Staged))
        acquired = await self._discover(selection)
        if acquired is None:
          raise ExtensionAcquisitionError(
            f"{selection.name}@{selection.version} is missing after startup installation"
          )
        self._validate_installed_association(acquired, result.association)
        LOGGER.info(
          "Verified restored Extension distribution %s@%s",
          selection.name,
          selection.version,
        )
      LOGGER.info(
        "Applied %d Extension distributions in %.2fs",
        len(applied),
        time.monotonic() - started,
      )
    return bool(applied) or write_failed

  def _apply_startup_batch(
    self,
    staged: tuple[tuple[ExtensionParticipation, Staged], ...],
    directory: Path,
    on_progress: typing.Callable[[], None],
  ) -> tuple[set[str], bool]:
    applied: set[str] = set()
    write_failed = False
    failed_batch_plans = 0
    # Bound the extra resolutions when many wheels are broken.
    batch_plan_budget = max(1, len(staged) // 2)
    constraints = directory / "startup-constraints.txt"

    def attempt(batch: tuple[tuple[ExtensionParticipation, Staged], ...]) -> None:
      nonlocal failed_batch_plans, write_failed
      projects = tuple(canonicalize_name(item.association.project) for _, item in batch)
      before = self._environment_package_versions()
      protected = {
        name: version for name, version in before.items() if name not in projects
      }
      constraints.write_text(
        "".join(f"{name}==={version}\n" for name, version in sorted(protected.items())),
        encoding="utf-8",
      )
      try:
        apply_startup_wheels(
          tuple(item.wheel for _, item in batch), constraints, set(protected)
        )
      except (StartupWheelPlanError, StartupWheelInstallError) as error:
        install_failed = isinstance(error, StartupWheelInstallError)
        if install_failed:
          write_failed = True
          importlib.invalidate_caches()
          self._assert_environment_packages_preserved(before, *projects)
        if len(batch) == 1:
          selection, _ = batch[0]
          self.startup_install_failures[selection.name] = (selection.version, str(error))
          LOGGER.warning(
            "Could not install enabled Extension %s@%s: %s",
            selection.name,
            selection.version,
            error,
          )
          on_progress()
        elif install_failed:
          for item in batch:
            attempt((item,))
        else:
          failed_batch_plans += 1
          split = len(batch) // 2
          resolve(batch[:split])
          resolve(batch[split:])
      else:
        importlib.invalidate_caches()
        self._assert_environment_packages_preserved(before, *projects)
        applied.update(selection.name for selection, _ in batch)
        on_progress()

    def resolve(batch: tuple[tuple[ExtensionParticipation, Staged], ...]) -> None:
      if failed_batch_plans >= batch_plan_budget:
        for item in batch:
          attempt((item,))
      else:
        attempt(batch)

    resolve(staged)
    return applied, write_failed

  async def _require_startup_selections(
    self, peer_id: PeerRef, selections: tuple[ExtensionParticipation, ...]
  ) -> None:
    current = await self.store.list_participations(peer_id)
    if {p.name: p.identity for p in current if p.enabled} != {
      p.name: p.identity for p in selections
    }:
      raise ExtensionStateConflictError(
        "Peer selections changed during startup restoration"
      )

  async def _require_enabled(
    self, selection: ExtensionParticipation
  ) -> ExtensionParticipation:
    current = await self.store.get_participation(selection.peer_id, selection.name)
    return require_enabled_selection(selection, current)

  async def _acquire(
    self,
    selection: ExtensionParticipation,
    *,
    registry: tuple[ReleaseResolver, DistributionConsumer] | None = None,
  ) -> Installed:
    if selection.distribution != "python":
      raise ExtensionCompatibilityError(
        f"Cannot start {selection.distribution} on this Peer"
      )
    if self._loaded.get(selection.name) not in (None, selection.artifact):
      raise ExtensionRestartRequiredError(
        f"{selection.name} was already imported from a different selection"
      )
    installed = await self._prepare_python(selection, None, restore=True, registry=registry)
    assert isinstance(installed, Installed)
    return installed

  async def _start(
    self,
    app: fastapi.FastAPI,
    state: InstalledExtension,
    selection: ExtensionParticipation,
    installed: Installed | None = None,
  ) -> RunningExtension:
    existing = self.running.get(state.name)
    if existing is not None:
      if existing.model.selection.identity != selection.identity:
        raise ExtensionRestartRequiredError(
          f"A different selection of {state.name} is already running"
        )
      return existing
    prepared = installed or await self._acquire(selection)
    return await self._start_acquired(
      app, state, selection, prepared.association, prepared.acquired
    )

  def _load(
    self, pin: ExtensionParticipation, modules: DistributionModules
  ) -> type[ExtensionBase]:
    try:
      extension = modules.load(ExtensionBase)
    except BaseException:
      # A failed import can leave submodules in the interpreter.
      package = modules.package_name
      if package in sys.modules or any(
        key.startswith(package + ".") for key in sys.modules
      ):
        self._loaded[pin.name] = pin.artifact
      raise
    self._loaded[pin.name] = pin.artifact
    return extension

  async def _start_acquired(
    self,
    app: fastapi.FastAPI,
    state: InstalledExtension,
    selection: ExtensionParticipation,
    association: PythonReleaseDescriptor,
    acquired: AcquiredDistribution,
  ) -> RunningExtension:
    runtime_id = state.name.partition("/")[2]
    if association.entry_point.name.replace("_", "-") != runtime_id:
      raise ExtensionCompatibilityError(
        "Python entry point does not represent the installed Extension identity"
      )
    modules = DistributionModules(acquired)
    try:
      claim = ExtensionRuntimeClaim.acquire(runtime_id)
    except ExtensionRuntimeClaimConflictError as error:
      raise ExtensionStateConflictError(str(error)) from error
    try:
      with _startup_step("import"):
        extension = self._load(selection, modules)
      model = _ActiveExtensionModel(state.name, dict(state.config), self.store, selection)
      extension.bind(model)
    except BaseException:
      claim.release()
      raise
    running = RunningExtension(model, association, extension, claim)
    try:
      with _startup_step("hook"):
        await extension.on_start_async(app)
      modules.assert_origins()
    except BaseException as error:
      await self._stop(running, cause=error)
      raise
    self.running[state.name] = running
    return running

  async def _stop(
    self, running: RunningExtension, *, cause: BaseException | None = None
  ) -> None:
    """Normal stop can be retried. Failed candidates must relinquish every claim."""
    running.phase = "stopping"
    extension = running.extension_class
    errors: list[BaseException] = []
    try:
      await extension.on_close()
    except BaseException as error:
      if cause is None:
        raise
      errors.append(error)
    for release in (
      extension.unpublish,
      extension.unbind,
      extension.release_runtime,
      running.claim.release,
    ):
      try:
        release()
      except Exception as error:
        if cause is None:
          raise
        errors.append(error)
    self.running.pop(running.model.name, None)
    if errors and cause is not None:
      raise BaseExceptionGroup("Extension cleanup failed", [cause, *errors])

  async def _activate(
    self,
    app: fastapi.FastAPI,
    pin: ExtensionParticipation,
    *,
    online: bool,
    installed: Installed | None = None,
  ) -> ExtensionParticipation:
    name = pin.name
    current_core().admit = self._admit
    with _startup_step("selection"):
      state, pin = await self.store.get_activation(pin)
    existing = self.running.get(name)
    running = await self._start(app, state, pin, installed)
    publish = False
    publication_error = None
    try:
      with _startup_step("selection"):
        current = await self._require_enabled(pin)
      publish = online and bool(running.extension_class.published_peer_capabilities())
      if publish:
        try:
          await PeerManager.refresh_self(settings.peer_lease_ttl_seconds)
        except Exception as error:
          publication_error = error
        current = await self._require_enabled(pin)
    except BaseException as error:
      if existing is None or isinstance(error, ExtensionStateConflictError):
        try:
          await self._stop(running, cause=error)
        finally:
          if publish:
            try:
              await PeerManager.refresh_self(settings.peer_lease_ttl_seconds)
            except Exception:
              LOGGER.exception("Could not withdraw %s capability", name)
      raise
    running.phase = "active"
    if publication_error is not None:
      raise publication_error
    self._operations.pop(name, None)
    return current

  async def enable(
    self,
    name: str,
    *,
    peer_id: PeerRef,
    app: fastapi.FastAPI | None = None,
  ) -> ExtensionParticipation:
    validate_coordinate(name)
    self._require_available(name)
    runtime_app = app or self.fastapi_app
    if runtime_app is None:
      raise ExtensionRuntimeError("FastAPI app is required to enable an Extension")
    self.fastapi_app = runtime_app
    async with self._runtime_lock:
      self._require_available(name)
      pin = await self.store.set_participation_enabled(peer_id, name, True)
      try:
        return await self._activate(runtime_app, pin, online=True)
      except Exception as error:
        self._operations[name] = Failure("activate", str(error))
        raise

  async def disable(self, name: str, *, peer_id: PeerRef) -> ExtensionParticipation:
    validate_coordinate(name)
    async with self._runtime_lock:
      running = self.running.get(name)
      if running is None:
        self._require_available(name)
        return await self.store.set_participation_enabled(peer_id, name, False)
      if (
        running.phase == "draining"
        or asyncio.current_task() in running.users
        or self._environment_application_pending
      ):
        raise ExtensionStateConflictError(f"{name} cannot stop during this operation")
      previous = running.phase
      running.phase = "draining"
    # Work may call other host operations. Never wait for it under the host lock.
    try:
      if running.users:
        try:
          async with asyncio.timeout(settings.peer_http_timeout_seconds):
            await running.idle.wait()
        except TimeoutError as error:
          raise ExtensionStateConflictError(f"{name} still has active work") from error
      async with self._runtime_lock:
        if self.running.get(name) is not running or self._environment_application_pending:
          raise ExtensionStateConflictError(f"{name} changed during shutdown")
        published = bool(running.extension_class.published_peer_capabilities())
        await self._stop(running)
        try:
          return await self.store.set_participation_enabled(peer_id, name, False)
        finally:
          if published:
            await PeerManager.refresh_self(settings.peer_lease_ttl_seconds)
    finally:
      if running.phase == "draining":
        running.phase = previous

  async def _restore_reader(self, pin: ExtensionParticipation) -> None:
    if (
      pin.distribution != "python"
      or pin.config_schema is None
      or _REVIEWED_READERS.get(pin.name) != pin.version
      or pin.source_repository not in (None, "https://github.com/InKCre/impl-py")
    ):
      return
    slug = pin.name.partition("/")[2]
    package = slug.replace("-", "_")
    async with graph_uow() as uow:
      if not await uow.blocks.has_resolver_prefix(f"extensions.{package}."):
        return
    acquired = await self._discover(pin)
    if (
      acquired is None
      or canonicalize_name(acquired.record.python.project) != f"inkcre-ext-{slug}"
      or acquired.entry_point.name != package
      or acquired.entry_point.value != f"extensions.{package}:Extension"
      or (
        pin.source_repository
        and not installed_from_repository(acquired, pin.source_repository)
      )
    ):
      raise ExtensionCompatibilityError(
        f"No verified local reader for {pin.name}@{pin.version}"
      )
    modules = DistributionModules(acquired)
    # The SDK checks imports after load. A disabled reader must also reject a
    # shadowing checkout before running even its package initializer.
    spec = await asyncio.to_thread(importlib.util.find_spec, modules.package_name)
    entry = acquired.distribution.locate_file(f"extensions/{package}/__init__.py")
    if (
      not spec
      or not spec.origin
      or Path(spec.origin).resolve() != Path(str(entry)).resolve()
    ):
      raise ExtensionCompatibilityError(f"Local reader for {pin.name} is shadowed")
    if await self.store.get_participation(pin.peer_id, pin.name) != pin:
      return
    self._load(pin, modules).load_decoders()
    modules.assert_origins()

  async def start_enabled(
    self,
    app: fastapi.FastAPI,
    *,
    on_extension_completed: typing.Callable[[], None] | None = None,
  ) -> None:
    """Restore exact local selections without installing into the serving process."""
    self.fastapi_app = app
    peer_id = PeerManager.get_current_peer_ref()
    current_core().admit = self._admit
    async with self._runtime_lock:
      pins = await self.store.list_participations(peer_id)
      install_failures = {
        pin.name: self.startup_install_failures[pin.name][1]
        for pin in pins
        if pin.enabled
        and pin.name in self.startup_install_failures
        and self.startup_install_failures[pin.name][0] == pin.version
      }
      self.startup_install_failures.clear()
      prepare_pins = tuple(
        pin
        for pin in pins
        if pin.enabled
        and pin.distribution == "python"
        and pin.name not in self.running
        and pin.name not in install_failures
      )
      registry = None
      registry_error = None
      if any(pin.source_repository is None for pin in prepare_pins):
        started = time.perf_counter()
        try:
          registry = await self._operation_consumers()
        except Exception as error:
          registry_error = error
        LOGGER.info(
          "Cold restore Registry configuration in %.3fs", time.perf_counter() - started
        )

      slots = asyncio.Semaphore(_STARTUP_PREPARATION_CONCURRENCY)
      timings_by_name = {pin.name: {} for pin in pins}

      async def prepare(pin: ExtensionParticipation) -> Installed | Exception:
        timings = timings_by_name[pin.name]
        token = _startup_timings.set(timings)
        try:
          if pin.source_repository is None and registry_error is not None:
            raise ExtensionRegistryError(
              "Could not configure the Peer Extension Registry"
            ) from (registry_error)
          async with slots:
            return await self._acquire(pin, registry=registry)
        except Exception as error:
          return error
        finally:
          _startup_timings.reset(token)

      async with asyncio.TaskGroup() as tasks:
        pending = {pin.name: tasks.create_task(prepare(pin)) for pin in prepare_pins}
        # Imports and hooks publish process-wide routes and catalogs in selection order.
        for pin in pins:
          timings = timings_by_name[pin.name]
          token = _startup_timings.set(timings)
          try:
            if not pin.enabled:
              await self._restore_reader(pin)
              continue
            if pin.name in install_failures:
              self._operations[pin.name] = Failure("install", install_failures[pin.name])
              continue
            if pin.distribution is None:
              resolver, _ = await self._operation_consumers()
              release = await asyncio.to_thread(
                self._resolve,
                pin.name,
                pin.version,
                allow_yanked=True,
                release_client=resolver,
              )
              require_python_association(release)
              pin = await self.store.resolve_legacy_python_participation(
                peer_id, pin.name, pin.version
              )
            prepared = await pending[pin.name] if pin.name in pending else None
            if isinstance(prepared, Exception):
              raise prepared
            await self._activate(app, pin, online=False, installed=prepared)
          except Exception as error:
            self._operations[pin.name] = Failure("activate", str(error))
            LOGGER.exception("Cold restore failed for %s", pin.name)
          finally:
            _startup_timings.reset(token)
            if pin.enabled:
              if on_extension_completed is not None:
                on_extension_completed()
              LOGGER.info(
                "Cold restore timings for %s: %s",
                pin.name,
                " ".join(f"{key}={seconds:.3f}" for key, seconds in timings.items()),
              )

  async def close_running(self) -> None:
    async with self._runtime_lock:
      await self._close_running_locked()

  async def close_running_for_environment_application(self) -> None:
    """Close extensions while select owns the lock and fences other mutations."""
    await self._close_running_locked()

  async def _close_running_locked(self) -> None:
    failures: list[Exception] = []
    for running in tuple(self.running.values()):
      try:
        await self._stop(running)
      except Exception as error:
        failures.append(error)
    if len(failures) == 1:
      raise failures[0]
    if failures:
      raise ExceptionGroup("Extension shutdown failed", failures)


EXTENSION_HOST = ExtensionHost()


__all__ = [
  "EXTENSION_MANAGEMENT_CAPABILITY",
  "EXTENSION_HOST",
  "EmptyConfig",
  "ExtensionBase",
  "ExtensionDelegationError",
  "ExtensionHost",
  "ExtensionHostError",
  "InstalledExtension",
  "PublicHTTPRoute",
]
