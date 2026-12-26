from __future__ import annotations

from inkcre_core.context import can_execute, current_core
from inkcre_core.configuration import declared_models

import abc
import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import typing
from typing import Optional as Opt
from typing_extensions import TypeVar

from inkcre_core.database_contract.jobs import SourceCommand
from inkcre_core.persistence.source.repository import SourceRepository
from inkcre_core.persistence.source.uow import SourceUnitOfWork, source_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import (
  SourceCollectParameters,
  SourceModel,
  SourceID,
  SourceTypesModel,
  SourceUpdateForm,
)
from inkcre_core.validation import input_path
from .resolver import SOURCE_RESOLVER_ID, SourceContent
from .search import SearchableSource
from .linked import ReferenceSource


class SourceNotFoundError(LookupError):
  """A Source instance or persisted type does not exist."""


async def _require_source(
  sources: SourceRepository, source_id: SourceID, *, lock: bool = False
) -> SourceModel:
  source = await sources.get(source_id, lock=lock)
  if source is None:
    raise SourceNotFoundError(f"Source {source_id} does not exist")
  return source


class UnsupportedSourceCommandError(ValueError):
  """The catalog explicitly does not support the requested collection mode."""


class EmptySourceCommandConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")


ConfigTV = TypeVar("ConfigTV", bound=pydantic.BaseModel)
CollectT = TypeVar("CollectT", bound=pydantic.BaseModel, default=EmptySourceCommandConfig)
BackfillT = TypeVar("BackfillT", bound=pydantic.BaseModel, default=typing.Never)


class SourceBase(abc.ABC, typing.Generic[ConfigTV, CollectT, BackfillT]):
  """InkCre Source Base class.

  Configuration is loaded from the database. Instantiate a source when it is
  used instead of caching configuration separately.
  """

  __configschema__: typing.ClassVar[dict[str, typing.Any]]
  __configcls__: typing.ClassVar[type[pydantic.BaseModel]]
  __collectconfigcls__: typing.ClassVar[type[pydantic.BaseModel]]
  __backfillconfigcls__: typing.ClassVar[type[pydantic.BaseModel] | None]

  def __init_subclass__(
    cls,
    config_cls: type[ConfigTV] | None = None,
    collect_config_cls: type[pydantic.BaseModel] = EmptySourceCommandConfig,
    backfill_config_cls: type[pydantic.BaseModel] | None = None,
    **kwargs,
  ) -> None:
    config, collect, backfill = declared_models(cls, SourceBase) or (
      None,
      EmptySourceCommandConfig,
      typing.Never,
    )
    model = config_cls or config
    if model is None:
      raise TypeError("Declare SourceBase[Config] or provide config_cls")
    cls.__configcls__ = model
    cls.__configschema__ = model.model_json_schema()
    # Older wheels supply command models as keywords on SourceBase[Config].
    cls.__collectconfigcls__ = (
      collect_config_cls if collect is EmptySourceCommandConfig else collect
    )
    cls.__backfillconfigcls__ = (
      backfill_config_cls if backfill is typing.Never else backfill
    )
    super().__init_subclass__(**kwargs)
    SourceManager.add_source_type(cls)

  def __init__(self, _id: SourceID) -> None:
    self._id = _id

  async def _run_command(self, job: JobModel, request: SourceCollectParameters) -> None:
    if request.command == "backfill":
      await self.backfill(job, self.validate_backfill_config(request.config))
    else:
      await self.collect(job, self.validate_collect_config(request.config))

  @abc.abstractmethod
  async def collect(self, job: JobModel, config: CollectT) -> None:
    """Collect new data and let failures propagate to the job."""

  async def backfill(self, job: JobModel, config: BackfillT) -> None:
    del job, config
    raise NotImplementedError(f"{self.__class__.__name__} does not support backfill")

  async def record(self, data: typing.Any) -> None:
    """Record a delivery such as a webhook and let failures propagate."""
    raise NotImplementedError(f"{self.__class__.__name__} does not support passive record")

  async def get_config(self) -> ConfigTV:
    """Read and validate current Source configuration in a short scope."""
    async with source_uow() as uow:
      source = await _require_source(uow.sources, self._id)
      return typing.cast(ConfigTV, self.__configcls__.model_validate(source.config))

  def validate_collect_config(self, config: dict) -> CollectT:
    return typing.cast(CollectT, self.__collectconfigcls__.model_validate(config))

  def validate_backfill_config(self, config: dict) -> BackfillT:
    if self.__backfillconfigcls__ is None:
      raise NotImplementedError(f"{self.__class__.__name__} does not support backfill")
    return typing.cast(BackfillT, self.__backfillconfigcls__.model_validate(config))

  async def get_state(self) -> dict:
    async with source_uow() as uow:
      source = await _require_source(uow.sources, self._id)
      return source.state or {}

  async def set_state(self, state: dict) -> None:
    async with source_uow() as uow:
      source = await _require_source(uow.sources, self._id, lock=True)
      if source.state != state:
        source.state = state
        await uow.sources.save(source)


type RegisteredSource = SourceBase[typing.Any, typing.Any, typing.Any]


class SourceManager:
  """

  - Run collect method of all configured sources
  - Add, remove and configure source instances
  - Add, remove sources
  """

  _SOURCE_CLASSES: dict[str, type[RegisteredSource]] = {}

  @classmethod
  def add_source_type(cls, source_cls: type[RegisteredSource]) -> None:
    """Register a source type in memory without external side effects."""
    source_type = source_cls.__module__ + "." + source_cls.__qualname__
    cls._SOURCE_CLASSES[source_type] = source_cls

  @classmethod
  async def sync_source_types_async(
    cls, source_classes: dict[str, type[RegisteredSource]] | None = None
  ) -> None:
    registered = cls._SOURCE_CLASSES if source_classes is None else source_classes
    rows = [
      dict(
        id=source_type,
        description=source_cls.__doc__ or "No description.",
        config_schema=source_cls.__configschema__,
        collect_config_schema=source_cls.__collectconfigcls__.model_json_schema(),
        backfill_config_schema=(
          None
          if source_cls.__backfillconfigcls__ is None
          else source_cls.__backfillconfigcls__.model_json_schema()
        ),
      )
      for source_type, source_cls in registered.items()
    ]
    async with source_uow() as uow:
      await uow.sources.sync_types(rows)

  @classmethod
  def source_class(cls, source_type: str) -> type[RegisteredSource] | None:
    return cls._SOURCE_CLASSES.get(source_type)

  @classmethod
  def reference_sources(cls, url: str) -> tuple[type[ReferenceSource], ...]:
    """Identify local native readers for a reference, without opening an account."""

    return tuple(
      owner
      for owner in cls._SOURCE_CLASSES.values()
      if issubclass(owner, ReferenceSource)
      and can_execute(owner)
      and owner.accepts_reference(url)
    )

  @classmethod
  def has_source_type(cls, source_type: str) -> bool:
    return source_type in cls._SOURCE_CLASSES

  @classmethod
  def supports_backfill(cls, source_type: str) -> bool:
    source_cls = cls._SOURCE_CLASSES.get(source_type)
    return source_cls is not None and source_cls.__backfillconfigcls__ is not None

  @classmethod
  async def get_source_ins(cls, source_id: SourceID) -> RegisteredSource:
    """Reuse an instance only for a live Source and its current plugin class."""
    source = await cls.get(source_id)
    cache = current_core().sources
    if source is None:
      cache.pop(source_id, None)
      raise SourceNotFoundError(f"Source {source_id} does not exist")
    source_class = cls.source_class(source.type)
    if source_class is None:
      raise ValueError(f"Source class {source.type} not registered.")
    if not can_execute(source_class):
      raise SourceNotFoundError("Source is inactive on this Peer")
    if type(cache.get(source_id)) is not source_class:
      cache[source_id] = source_class(_id=source_id)
    return cache[source_id]

  @classmethod
  async def create(
    cls,
    type_: str,
    nickname: Opt[str] = None,
    config: dict | None = None,
    storage: int | None = None,
  ) -> SourceModel:
    async with source_uow() as uow:
      with input_path("config"):
        normalized = cls.normalize_config(
          type_, config or {}, await uow.sources.get_type(type_)
        )
      source = SourceModel(
        type=type_, nickname=nickname, config=normalized, storage=storage
      )
      await uow.sources.save(source)
      return source

  @classmethod
  def normalize_config(
    cls,
    type_: str,
    config: dict,
    catalog: SourceTypesModel | None,
    *,
    command: SourceCommand | None = None,
  ) -> dict:
    """Accept catalog-only input without requiring local execution capability."""
    if catalog is None:
      raise SourceNotFoundError(f"Source type {type_!r} does not exist")
    source_class = cls._SOURCE_CLASSES.get(type_)
    if command == "backfill":
      schema = catalog.backfill_config_schema
      model = source_class.__backfillconfigcls__ if source_class else None
    elif command == "collect":
      schema = catalog.collect_config_schema
      model = source_class.__collectconfigcls__ if source_class else None
    else:
      schema = catalog.config_schema
      model = source_class.__configcls__ if source_class else None
    if schema is None:
      raise UnsupportedSourceCommandError(
        f"Source type {type_!r} does not support {command}"
      )
    if model is not None:
      return model.model_validate(config).model_dump(mode="json")
    jsonschema.Draft202012Validator(schema).validate(config)
    return config

  @classmethod
  async def get(cls, source_id: SourceID) -> SourceModel | None:
    async with source_uow() as uow:
      return await uow.sources.get(source_id)

  @classmethod
  async def search_target(
    cls, block_id: int
  ) -> tuple[SourceModel, SearchableSource] | None:
    """Resolve a live anchor against the loaded Source registry."""
    async with source_uow() as uow:
      source = await uow.sources.get_by_block(block_id)
    if source is None or source.id is None:
      return None
    source_class = cls._SOURCE_CLASSES.get(source.type)
    if (
      source_class is None
      or not issubclass(source_class, SearchableSource)
      or not can_execute(source_class)
    ):
      return None
    factory: type[RegisteredSource] = source_class
    return source, typing.cast(SearchableSource, factory(_id=source.id))

  @classmethod
  async def get_type(cls, type_: str) -> SourceTypesModel | None:
    async with source_uow() as uow:
      return await uow.sources.get_type(type_)

  @classmethod
  async def list_sources(
    cls, *, limit: int | None = None, cursor: SourceID | None = None
  ) -> tuple[list[SourceModel], SourceID | None]:
    async with source_uow() as uow:
      return await uow.sources.list_sources(limit=limit, cursor=cursor)

  @classmethod
  async def list_types(
    cls, *, limit: int | None = None, cursor: str | None = None
  ) -> tuple[list[SourceTypesModel], str | None]:
    async with source_uow() as uow:
      return await uow.sources.list_types(limit=limit, cursor=cursor)

  @classmethod
  async def discover_types(cls, *, limit: int, after: str | None = None) -> list[dict]:
    """Read catalog metadata only, including types not registered on this Peer."""
    async with source_uow() as uow:
      return await uow.sources.discover_types(limit=limit, after=after)

  @classmethod
  async def update(cls, source_id: SourceID, form: SourceUpdateForm) -> SourceModel:
    async with source_uow() as uow:
      source = await _require_source(uow.sources, source_id, lock=True)
      changes = form.model_dump(exclude_unset=True)
      if "config" in changes:
        with input_path("config"):
          changes["config"] = cls.normalize_config(
            source.type, changes["config"], await uow.sources.get_type(source.type)
          )
      if any(getattr(source, field) != value for field, value in changes.items()):
        for field, value in changes.items():
          setattr(source, field, value)
        await uow.sources.save(source)
      if "nickname" in changes and source.block is not None:
        await cls.ensure_block_async(source, uow)
      return source

  @classmethod
  async def delete(cls, source_id: SourceID) -> bool:
    """Delete configuration only; collected graph and scheduled commands remain."""
    async with source_uow() as uow:
      source = await uow.sources.get(source_id)
      if source is None:
        return False
      await uow.sources.delete(source)
    current_core().sources.pop(source_id, None)
    return True

  @classmethod
  async def ensure_block_async(
    cls, source: SourceModel, uow: SourceUnitOfWork
  ) -> BlockModel:
    """Create/reuse a Source anchor in the caller's graph/state transaction."""
    if source.id is None:
      raise ValueError("Source must be persisted before creating its anchor")
    locked = (
      source
      if uow.sources.can_reuse_lock(source)
      else await _require_source(uow.sources, source.id, lock=True)
    )
    content = SourceContent(
      id=source.id, type=locked.type, nickname=locked.nickname
    ).model_dump_json()
    if locked.block is None:
      block = await uow.graph.blocks.create(
        BlockForm(resolver=SOURCE_RESOLVER_ID, content=content)
      )
      locked.block = block.id
      await uow.sources.save(locked)
      return block
    block = await uow.graph.blocks.get(locked.block)
    if block is None:
      raise RuntimeError("Source anchor reference does not resolve")
    if block.resolver != SOURCE_RESOLVER_ID or block.content != content:
      block.resolver = SOURCE_RESOLVER_ID
      block.storage = None
      block.content = content
      await uow.graph.blocks.save(block)
    return block
