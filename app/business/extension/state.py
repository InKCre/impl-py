from __future__ import annotations

from collections.abc import Callable
import typing
import uuid

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic

from inkcre_core.persistence.extension.repository import ExtensionRepository
from inkcre_core.persistence.extension.uow import extension_read, extension_uow
from inkcre_core.schemas.extension import ExtensionInstallation, ExtensionModel

from .errors import (
  ExtensionNotInstalledError,
  ExtensionRestartRequiredError,
  ExtensionStateConflictError,
)


class InstalledExtension(pydantic.BaseModel, frozen=True):
  """Shared Extension identity, configuration, and producer-owned state."""

  name: str
  nickname: str | None = None
  config: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
  state: dict[str, typing.Any] = pydantic.Field(default_factory=dict, exclude=True)


class ExtensionParticipation(pydantic.BaseModel, frozen=True):
  """One Peer’s exact native selection and independent enabled intent."""

  name: str
  peer_id: uuid.UUID
  distribution: str | None
  version: str
  enabled: bool
  source_repository: str | None = None
  config_schema: dict[str, typing.Any] | None = None

  @property
  def artifact(self) -> tuple[str, str | None]:
    return self.version, self.source_repository

  @property
  def identity(self) -> tuple[str | None, str, str | None]:
    return self.distribution, *self.artifact

  def check_replacement(self, current: ExtensionParticipation | None) -> None:
    if current and current.enabled and current.identity != self.identity:
      raise ExtensionStateConflictError(
        f"Cannot change {self.name} selection while it is enabled on this Peer"
      )


class PeerExtension(typing.NamedTuple):
  name: str
  nickname: str | None
  selection: ExtensionParticipation | None


def require_enabled_selection(
  selection: ExtensionParticipation, current: ExtensionParticipation | None
) -> ExtensionParticipation:
  if current is None or not current.enabled or current.identity != selection.identity:
    raise ExtensionStateConflictError(
      f"{selection.name} selection or enabled intent changed while startup was running"
    )
  return current


StateMutation: typing.TypeAlias = Callable[[dict[str, typing.Any]], dict[str, typing.Any]]
ConfigStateMutation: typing.TypeAlias = Callable[
  [dict[str, typing.Any], dict[str, typing.Any]],
  tuple[dict[str, typing.Any], dict[str, typing.Any]],
]


class ExtensionStateService:
  """Transactional adapter over shared identity and Peer-scoped state."""

  @staticmethod
  async def _locked(repository: ExtensionRepository, name: str) -> ExtensionModel:
    row = await repository.get(name, lock=True)
    if row is None:
      raise ExtensionNotInstalledError(f"{name} is not installed")
    return row

  @staticmethod
  def _extension(model: ExtensionModel) -> InstalledExtension:
    return InstalledExtension.model_validate(model, from_attributes=True)

  @staticmethod
  def _participation(
    name: str, peer_id: uuid.UUID, installation: ExtensionInstallation
  ) -> ExtensionParticipation:
    return ExtensionParticipation(name=name, peer_id=peer_id, **installation)

  async def list(self) -> tuple[InstalledExtension, ...]:
    async with extension_read() as repository:
      return tuple(self._extension(row) for row in await repository.list())

  async def peer_extensions(
    self,
    peer_id: uuid.UUID,
    *,
    name: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
  ) -> tuple[typing.Sequence[PeerExtension], str | None]:
    async with extension_read() as repository:
      rows, next_cursor = await repository.peer_extensions(
        peer_id, name=name, limit=limit, cursor=cursor
      )
    return [
      PeerExtension(
        name,
        nickname,
        self._participation(name, peer_id, installation)
        if installation is not None
        else None,
      )
      for name, nickname, installation in rows
    ], next_cursor

  async def get(self, name: str) -> InstalledExtension | None:
    async with extension_read() as repository:
      row = await repository.get(name)
      return self._extension(row) if row is not None else None

  async def get_activation(
    self, selection: ExtensionParticipation
  ) -> tuple[InstalledExtension, ExtensionParticipation]:
    async with extension_read() as repository:
      model = await repository.get(selection.name)
      installation = model.installations.get(str(selection.peer_id)) if model else None
      current = require_enabled_selection(
        selection,
        self._participation(selection.name, selection.peer_id, installation)
        if installation is not None
        else None,
      )
      assert model is not None
      return self._extension(model), current

  async def uninstall(self, name: str) -> None:
    async with extension_uow() as repository:
      row = await self._locked(repository, name)
      if row.installations:
        raise ExtensionStateConflictError(
          f"Cannot uninstall {name} while Peer selections remain"
        )
      if row.state:
        raise ExtensionStateConflictError(
          f"Cannot uninstall {name} while Extension state is not empty"
        )
      await repository.delete(row)

  async def update_config(
    self,
    name: str,
    config: dict[str, typing.Any],
    *,
    peer_id: uuid.UUID | None = None,
    patch: bool = False,
    active: tuple[ExtensionParticipation, type[pydantic.BaseModel]] | None = None,
  ) -> InstalledExtension:
    async with extension_uow() as repository:
      row = await self._locked(repository, name)
      candidate = row.config | config if patch else config
      if peer_id is not None:
        selection = row.installations.get(str(peer_id))
        if active is not None:
          expected, config_type = active
          if (
            selection is None
            or self._participation(name, peer_id, selection).identity != expected.identity
          ):
            raise ExtensionRestartRequiredError(
              f"{name} is running a different Peer selection"
            )
          # Validate the complete value, but a patch does not own omitted keys.
          validated = config_type.model_validate(candidate)
          candidate = (
            row.config | validated.model_dump(mode="json", include=set(config))
            if patch
            else validated.model_dump(mode="json")
          )
        elif selection and selection["config_schema"] is not None:
          jsonschema.Draft202012Validator(selection["config_schema"]).validate(candidate)
      row.config = candidate
      await repository.save(row)
      return self._extension(row)

  async def read_state(self, name: str) -> dict[str, typing.Any]:
    async with extension_read() as repository:
      state = await repository.get_state(name)
    if state is None:
      raise ExtensionNotInstalledError(f"{name} is not installed")
    return state

  async def mutate_state(
    self, name: str, transform: StateMutation
  ) -> dict[str, typing.Any]:
    async with extension_uow() as repository:
      row = await self._locked(repository, name)
      row.state = transform(dict(row.state))
      await repository.save(row)
      return dict(row.state)

  async def mutate_config_and_state(
    self,
    name: str,
    transform: ConfigStateMutation,
  ) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
    async with extension_uow() as repository:
      row = await self._locked(repository, name)
      config, state = transform(dict(row.config), dict(row.state))
      row.config = config
      row.state = state
      await repository.save(row)
      return dict(row.config), dict(row.state)

  async def list_participations(
    self, peer_id: uuid.UUID
  ) -> tuple[ExtensionParticipation, ...]:
    async with extension_read() as repository:
      rows = await repository.list_participations(peer_id)
      return tuple(
        self._participation(name, peer_id, installation) for name, installation in rows
      )

  async def get_participation(
    self, peer_id: uuid.UUID, name: str
  ) -> ExtensionParticipation | None:
    async with extension_read() as repository:
      installation = await repository.get_participation(name, peer_id)
      return (
        self._participation(name, peer_id, installation)
        if installation is not None
        else None
      )

  async def select_participation(
    self, pin: ExtensionParticipation, nickname: str
  ) -> ExtensionParticipation:
    name, peer_id = pin.name, pin.peer_id
    async with extension_uow() as repository:
      await repository.lock_peer_for_selection(peer_id)
      current = await repository.install_identity(name, nickname, peer_id)
      if current is not None:
        previous = self._participation(name, peer_id, current)
        if previous.identity == pin.identity:
          return previous
        pin.check_replacement(previous)
      installation = await repository.patch_participation(
        name,
        peer_id,
        {
          "distribution": pin.distribution,
          "version": pin.version,
          "source_repository": pin.source_repository,
          "config_schema": None,
          "enabled": False,
        },
        expected=None if current is None else {},
      )
      assert installation is not None
      return self._participation(name, peer_id, installation)

  async def resolve_legacy_python_participation(
    self, peer_id: uuid.UUID, name: str, version: str
  ) -> ExtensionParticipation:
    """Resolve an enabled legacy pin after its exact Python release was verified."""
    async with extension_uow() as repository:
      installation = await repository.patch_participation(
        name,
        peer_id,
        {"distribution": "python", "config_schema": None},
        expected={
          "distribution": None,
          "version": version,
          "source_repository": None,
          "enabled": True,
        },
      )
      if installation is None:
        raise ExtensionStateConflictError(
          f"{name} legacy selection changed before its Python distribution was resolved"
        )
      return self._participation(name, peer_id, installation)

  async def set_participation_enabled(
    self, peer_id: uuid.UUID, name: str, enabled: bool
  ) -> ExtensionParticipation:
    async with extension_uow() as repository:
      current = await repository.get_participation(name, peer_id, lock=True)
      if current is None:
        raise ExtensionNotInstalledError(f"{name} has no selection on this Peer")
      if enabled and current["distribution"] is None:
        raise ExtensionStateConflictError(
          f"{name} has unresolved legacy distribution; select its exact distribution first"
        )
      if current["enabled"] == enabled:
        return self._participation(name, peer_id, current)
      installation = await repository.patch_participation(
        name, peer_id, {"enabled": enabled}, expected={}
      )
      assert installation is not None
      return self._participation(name, peer_id, installation)

  async def remove_participation(self, peer_id: uuid.UUID, name: str) -> None:
    async with extension_uow() as repository:
      current = await repository.get_participation(name, peer_id, lock=True)
      if current is None:
        raise ExtensionNotInstalledError(f"{name} has no selection on this Peer")
      if current["enabled"]:
        raise ExtensionStateConflictError(
          f"Disable {name} on this Peer before removing its selection"
        )
      await repository.patch_participation(name, peer_id, None, expected={"enabled": False})

  async def update_participation_config_schema(
    self,
    selection: ExtensionParticipation,
    schema: dict[str, typing.Any],
  ) -> ExtensionParticipation:
    async with extension_uow() as repository:
      installation = await repository.patch_participation(
        selection.name,
        selection.peer_id,
        {"config_schema": schema},
        expected={
          "distribution": selection.distribution,
          "version": selection.version,
          "source_repository": selection.source_repository,
        },
      )
      if installation is None:
        raise ExtensionStateConflictError(
          f"{selection.name} selection changed while its configuration schema was loading"
        )
      return self._participation(selection.name, selection.peer_id, installation)


# Compatibility import for consumers of the former duplicate store protocol.
ExtensionStore = ExtensionStateService
