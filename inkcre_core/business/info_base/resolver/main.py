import abc
from collections.abc import Awaitable, Callable, Collection, Mapping
from copy import deepcopy
from dataclasses import dataclass
from functools import cached_property
import inspect
import json
from threading import RLock
from types import MappingProxyType
import typing
from typing import Optional as Opt
from weakref import WeakSet, WeakValueDictionary, ref

import pydantic

from inkcre_core.business.info_base.services import RelationService
from inkcre_core.configuration import declared_models, input_model
from inkcre_core.context import can_execute, execution_scope
from inkcre_core.validation import validation_lines
from inkcre_core.schemas.info_base.main import StarsGraphForm
from inkcre_core.schemas.info_base.block import BlockID, ResolverType, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel

from inkcre_core.persistence.info_base.repository import BlockRepository

from .contracts import (
  DuplicateResolverRegistrationError,
  TextProjectionContext,
  UnknownDraftResolverError,
  UnknownResolverError,
  UnknownResolverMethodError,
  ResolverMethodInputError,
)


@typing.runtime_checkable
class Draftable[Input: pydantic.BaseModel](typing.Protocol):
  """A draft consumes the exact model advertised for its Resolver."""

  @classmethod
  @abc.abstractmethod
  def create_graph(cls, input: Input, /) -> StarsGraphForm: ...


@dataclass(frozen=True)
class ResolverDraftCapability[Input: pydantic.BaseModel]:
  """One code-owned Resolver graph-drafting contract."""

  resolver: ResolverType
  description: str
  input_model: type[Input]
  resolver_cls: type[Draftable[Input]]


@dataclass(frozen=True)
class ResolverMethodContract[Input: pydantic.BaseModel]:
  """One typed public read method on a registered Resolver."""

  name: str
  description: str
  input_model: type[Input]

  @property
  def title(self) -> str:
    return self.input_model.__name__

  def validate(self, arguments: Mapping[str, object]) -> Input:
    try:
      return self.input_model.model_validate(arguments)
    except pydantic.ValidationError as error:
      raise ResolverMethodInputError.from_exception_data(
        self.title, validation_lines(error), hide_input=True
      ) from error

  @cached_property
  def _schema(self) -> dict[str, pydantic.JsonValue]:
    return self.input_model.model_json_schema()

  @cached_property
  def _call_key(self) -> str:
    # The Agent offers one call per input shape, regardless of Resolver-specific docs.
    schema = self.input_schema
    schema["title"] = self.name
    properties = schema["properties"]
    if isinstance(properties, dict):
      for parameter in properties.values():
        if isinstance(parameter, dict):
          parameter.pop("description", None)
    return json.dumps(schema, sort_keys=True)

  @property
  def input_schema(self) -> dict[str, pydantic.JsonValue]:
    return deepcopy(self._schema)

  def describe(self) -> dict[str, pydantic.JsonValue]:
    return {
      "name": self.name,
      "description": self.description,
      "input_schema": self.input_schema,
    }


@dataclass(frozen=True)
class ExternalResolverMethod[Input: pydantic.BaseModel](ResolverMethodContract[Input]):
  """An instance-bound external read, available only through explicit calls."""

  invoke: Callable[[Input], Awaitable[typing.Any]]
  accepts_text_query: bool = False


@dataclass(frozen=True)
class _BoundRead(ResolverMethodContract):
  owner: type["Resolver"]
  declaration: ResolverMethodContract

  @property
  def title(self) -> str:
    return f"{self.owner.__name__}_{self.name}_Arguments"

  @property
  def input_schema(self) -> dict[str, pydantic.JsonValue]:
    schema = self.declaration.input_schema
    schema["title"] = self.title
    return schema

  async def invoke(self, block: BlockModel, arguments: Mapping[str, object]) -> object:
    validated = self.validate(arguments)
    resolver = self.owner(block)
    value = getattr(resolver, self.name)(
      **{field: getattr(validated, field) for field in self.input_model.model_fields}
    )
    return await value if inspect.isawaitable(value) else value


# Neither the key nor the value should keep an unloaded extension alive.
_declarations: WeakValueDictionary[
  tuple[ref[Callable[..., object]], str], ResolverMethodContract
] = WeakValueDictionary()
_unsupported: WeakSet[Callable[..., object]] = WeakSet()


def _argument_field(parameter: inspect.Parameter) -> tuple[object, object]:
  annotation = parameter.annotation
  if annotation is parameter.empty or parameter.kind in (
    parameter.VAR_POSITIONAL,
    parameter.VAR_KEYWORD,
  ):
    raise TypeError("Resolver methods require typed, non-variadic parameters")
  if typing.get_origin(annotation) is Collection:
    annotation = tuple[typing.get_args(annotation)[0], ...]
  return annotation, ... if parameter.default is parameter.empty else parameter.default


def _read_contract(
  owner: type["Resolver"], name: str, function: Callable[..., object]
) -> _BoundRead:
  key = ref(function), name
  declaration = _declarations.get(key)
  if declaration is None:
    declaration = _declarations[key] = _declare(owner, name, function)
  return _BoundRead(
    name, declaration.description, declaration.input_model, owner, declaration
  )


def _declare(
  owner: type, name: str, function: Callable[..., object]
) -> ResolverMethodContract:
  fields = {
    key: _argument_field(parameter)
    for key, parameter in inspect.signature(function, eval_str=True).parameters.items()
    if key != "self"
  }
  create: Callable[..., type[pydantic.BaseModel]] = pydantic.create_model
  base = next((cls for cls in owner.__mro__ if name in vars(cls)), owner)
  model = create(
    f"{base.__name__}_{name}_Arguments",
    __config__=pydantic.ConfigDict(extra="forbid"),
    **fields,
  )
  method = ResolverMethodContract(
    name, inspect.getdoc(function) or name.replace("_", " "), model
  )
  # Only publish methods whose arguments can be described to clients.
  _ = method._schema
  return method


class ResolverManager:
  RESOLVER_CLS: dict[ResolverType, type["Resolver"]] = {}
  """Global resolver registry.

  Map ResolverType to Resolver class
  """

  @classmethod
  def register_resolver(cls, resolver_cls: type["Resolver"]) -> None:
    existing = cls.RESOLVER_CLS.get(resolver_cls.__rsotype__)
    if existing is resolver_cls:
      return
    if existing is not None:
      raise DuplicateResolverRegistrationError(
        resolver_cls.__rsotype__,
        existing,
        resolver_cls,
      )
    cls.RESOLVER_CLS[resolver_cls.__rsotype__] = resolver_cls

  @classmethod
  def get(cls, block: BlockModel) -> "Resolver":
    """Create resolver instance from block."""
    try:
      resolver_cls = cls.RESOLVER_CLS[block.resolver]
    except KeyError as error:
      raise UnknownResolverError(block.resolver) from error
    return resolver_cls(block)

  @classmethod
  def vector_excluded_resolvers(cls) -> tuple[ResolverType, ...]:
    return tuple(
      identity for identity, owner in cls.RESOLVER_CLS.items() if not owner.vector_index
    )

  @classmethod
  def _draft(cls, key: ResolverType) -> ResolverDraftCapability | None:
    owner = cls.RESOLVER_CLS.get(key)
    if (
      owner is None
      or owner.draft_description is None
      or owner.draft_input_model is None
      or not issubclass(owner, Draftable)
      or not can_execute(owner)
    ):
      return None
    return ResolverDraftCapability(
      key, owner.draft_description, owner.draft_input_model, owner
    )

  @classmethod
  def get_draft_capabilities(
    cls, resolvers: Collection[ResolverType] | None = None
  ) -> tuple[ResolverDraftCapability, ...]:
    """Snapshot currently executable drafts, optionally restricted to requested IDs."""
    keys = cls.RESOLVER_CLS if resolvers is None else set(resolvers)
    return tuple(draft for key in sorted(keys) if (draft := cls._draft(key)) is not None)

  @classmethod
  def get_draft_capability(cls, resolver: ResolverType) -> ResolverDraftCapability:
    draft = cls._draft(resolver)
    if draft is None:
      raise UnknownDraftResolverError(resolver)
    return draft

  @classmethod
  def method_table(cls, resolver: ResolverType) -> Mapping[str, _BoundRead] | None:
    """An empty method table is distinct from an unregistered Resolver."""
    owner = cls.RESOLVER_CLS.get(resolver)
    return owner._methods() if owner is not None else None

  @classmethod
  def get_method_contracts(
    cls, resolver: ResolverType
  ) -> tuple[ResolverMethodContract, ...]:
    """List typed public reads in method name order."""
    methods = cls.method_table(resolver)
    return tuple(methods.values()) if methods is not None else ()

  @classmethod
  def get_common_method_contracts(cls) -> tuple[ResolverMethodContract, ...]:
    """Common Resolver reads, available without per-type discovery."""
    return tuple(Resolver._methods().values())

  @classmethod
  def get_common_method_variants(cls) -> tuple[ResolverMethodContract, ...]:
    """One call per distinct argument list, in base then registration order."""
    common = Resolver._methods()
    variants: dict[str, ResolverMethodContract] = {}
    for owner in (Resolver, *cls.RESOLVER_CLS.values()):
      for name, method in owner._methods().items():
        if name in common:
          variants.setdefault(method.declaration._call_key, method.declaration)
    return tuple(variants.values())

  @classmethod
  def get_method_contract(cls, resolver: ResolverType, name: str) -> _BoundRead | None:
    methods = cls.method_table(resolver)
    return methods.get(name) if methods is not None else None

  @classmethod
  async def get_external_methods(
    cls, block: BlockModel
  ) -> tuple[ExternalResolverMethod, ...]:
    resolver_cls = cls.RESOLVER_CLS.get(block.resolver)
    if resolver_cls is None or not resolver_cls.has_external_methods:
      return ()
    return await resolver_cls(block).external_methods()

  @classmethod
  async def invoke_external_method(
    cls,
    block: BlockModel,
    name: str,
    arguments: Mapping[str, object],
    *,
    require_text_query: bool = False,
  ) -> typing.Any:
    for method in await cls.get_external_methods(block):
      if method.name == name and (not require_text_query or method.accepts_text_query):
        return await method.invoke(method.validate(arguments))
    raise UnknownResolverMethodError(f"Block has no available external method {name!r}")

  @classmethod
  async def invoke_method(
    cls,
    block: BlockModel,
    name: str,
    arguments: Mapping[str, object],
  ) -> typing.Any:
    """Validate and invoke one projected read method on an exact Block Resolver."""
    methods = cls.method_table(block.resolver)
    if methods is None:
      raise UnknownResolverError(block.resolver)
    contract = methods.get(name)
    if contract is None:
      raise UnknownResolverMethodError(
        f"Resolver {block.resolver!r} has no method {name!r}"
      )
    return await contract.invoke(block, arguments)

  @classmethod
  def match_media_type(cls, media_type: str | None) -> ResolverType | None:
    """Map one specific media type to an installed exact core resolver ID.

    Evidence precedence and generic/file fallback remain extension-owned.
    """
    if media_type is None:
      return None
    normalized = media_type.partition(";")[0].strip().lower()
    if not normalized or normalized in {
      "application/octet-stream",
      "binary/octet-stream",
      "application/binary",
    }:
      return None

    exact = {
      "text/plain": "core.text.v1",
      "text/markdown": "core.markdown.v1",
      "text/html": "core.html.v1",
      "application/xhtml+xml": "core.html.v1",
      "application/pdf": "core.pdf.v1",
      "application/epub+zip": "core.epub.v1",
      "application/zip": "core.zip.v1",
      "application/x-zip-compressed": "core.zip.v1",
    }
    resolver_id = exact.get(normalized)
    if resolver_id is None:
      family = normalized.partition("/")[0]
      resolver_id = {
        "image": "core.image.v1",
        "audio": "core.audio.v1",
        "video": "core.video.v1",
      }.get(family)
    return resolver_id if resolver_id in cls.RESOLVER_CLS else None


SolvedContentTV = typing.TypeVar("SolvedContentTV")
RawContentTV = typing.TypeVar("RawContentTV")
_UNSET = object()


class Resolver(abc.ABC, typing.Generic[SolvedContentTV, RawContentTV]):
  """Resolver resolves a star graph (a block and its direct relations)

  :tparam SolvedContentTV: The type of the solved content
  :tparam RawContentTV: The type of the raw content
  """

  __rsotype__: ResolverType
  """Resolver type

  Extension resolvers should be namespaced and versioned, e.g.,
  `extensions.twitter.tweet.v1`.
  """

  # Child resolver -> (declared relation fields, display preference).
  # This only describes which item to open. It never discards the child's index.
  lexical_parts: typing.ClassVar[dict[str, tuple[dict[str, str], int]]] = {}

  # Controls vector indexing for this block type and its incident relations.
  # Lexical projections and explicit Resolver reads are independent.
  vector_index: typing.ClassVar[bool] = True

  draft_description: typing.ClassVar[str | None] = None
  draft_input_model: typing.ClassVar[type[pydantic.BaseModel] | None] = None
  has_external_methods: typing.ClassVar[bool] = False
  # Lexical text is independent of whether this read creates child blocks.
  materializes_lexical_children: typing.ClassVar[bool] = False
  _read_methods: typing.ClassVar[Mapping[str, _BoundRead] | None] = None
  _discovery_lock = RLock()

  @classmethod
  def _methods(cls) -> Mapping[str, _BoundRead]:
    """Build once per concrete implementation, never per Block or persisted ID."""
    with cls._discovery_lock:
      if cls._read_methods is not None:
        return cls._read_methods
      methods: dict[str, _BoundRead] = {}
      complete = True
      for name, function in inspect.getmembers(cls, predicate=inspect.isfunction):
        if not name.startswith(("get_", "read_")) or function in _unsupported:
          continue
        try:
          methods[name] = _read_contract(cls, name, function)
        except NameError:
          # A deferred annotation may resolve once its module finishes loading.
          complete = False
        except (TypeError, pydantic.PydanticSchemaGenerationError):
          _unsupported.add(function)
      table = MappingProxyType(methods)
      if complete:
        cls._read_methods = table
      return table

  async def external_methods(self) -> tuple[ExternalResolverMethod, ...]:
    """Describe explicit external reads without contacting an external provider."""
    return ()

  def __init_subclass__(cls, rso_type: str | None, **kwargs) -> None:
    cls._read_methods = None
    if rso_type is not None:
      cls.__rsotype__ = rso_type
      if inputs := declared_models(cls, Draftable):
        (cls.draft_input_model,) = inputs
      ResolverManager.register_resolver(cls)
    super().__init_subclass__(**kwargs)

  def __init__(self, block: BlockModel, relations: Opt[tuple[RelationModel, ...]] = None):
    """Should never override __init__ in subclasses, use __post_init__ instead.

    :param block: Block to resolve.
    :param relations: Relations of the block.
    """
    self._block = block
    self.__relations = relations
    self.__solved_content: SolvedContentTV | object = _UNSET
    """Solved content is the content the resolver really works with,
    commonly from raw content.
    """
    inline_content = (
      typing.cast(RawContentTV, self._block.content)
      if self._block.storage is None
      else None
    )
    self.__post_init__(inline_content)

  def __post_init__(self, raw_content: Opt[RawContentTV] = None) -> None:
    """Optionally decode inline content. Storage pointers arrive as None."""

  @property
  def block_id(self) -> BlockID:
    """Get the block ID."""
    return typing.cast(BlockID, self._block.id)

  async def get_raw_content(
    self,
    *,
    refresh: typing.Annotated[
      bool, pydantic.Field(description="Reread current content.")
    ] = False,
  ) -> RawContentTV:
    """Read hydrated content: text or bytes, not a storage pointer."""
    return typing.cast(
      RawContentTV,
      await self._block.get_hydrated_content(refresh=refresh),
    )

  async def get_transfer_url(self) -> str | None:
    """Get a content transfer URL when available."""
    if self._block.storage is None:
      return None
    from inkcre_core.business.info_base.storage import StorageManager

    storage = await StorageManager.get_storage_async(self._block.storage)
    return storage.get_transfer_url(self._block.storage_pointer)

  async def get_solved_content(
    self,
    *,
    refresh: typing.Annotated[
      bool, pydantic.Field(description="Reread current content.")
    ] = False,
    materialize_missing: typing.Annotated[
      bool, pydantic.Field(description="Allow creation of missing derived information.")
    ] = True,
  ) -> SolvedContentTV:
    """Read the Resolver's typed interpretation of content."""
    if refresh or self.__solved_content is _UNSET:
      with execution_scope(type(self)) as active:
        self.__solved_content = await self._get_solved_content(
          refresh=refresh, materialize_missing=materialize_missing and active
        )
    return typing.cast(SolvedContentTV, self.__solved_content)

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> SolvedContentTV:
    del materialize_missing
    return typing.cast(
      SolvedContentTV,
      await self.get_raw_content(refresh=refresh),
    )

  def set_solved_content(self, content: SolvedContentTV) -> None:
    self.__solved_content = content

  async def get_relations(
    self,
    *,
    include_in: typing.Annotated[
      bool, pydantic.Field(description="Include relations pointing to this Block.")
    ] = True,
    include_out: typing.Annotated[
      bool, pydantic.Field(description="Include relations pointing from this Block.")
    ] = True,
    refresh: bool = False,
  ) -> tuple[RelationModel, ...]:
    """Read direct relations of this Block."""
    if not include_in and not include_out:
      return ()
    both = include_in and include_out
    if not refresh and self.__relations is not None:
      if both:
        return self.__relations
      return tuple(
        edge
        for edge in self.__relations
        if (edge.to_block_id if include_in else edge.from_block_id) == self.block_id
      )

    relations = await RelationService.get(
      block_id=self.block_id, include_in=include_in, include_out=include_out
    )
    if both:
      self.__relations = relations
    elif refresh:
      self.__relations = None
    return relations

  async def materialize_lexical_children(self, *, refresh: bool = False) -> None:
    """Older extensions implement extraction as a side effect of lexical text."""
    await self.get_text(context="lexical", materialize_missing=True, refresh=refresh)

  @abc.abstractmethod
  async def get_text(
    self,
    *,
    context: typing.Annotated[
      TextProjectionContext,
      pydantic.Field(description="Lexical projection is Block-local and non-recursive."),
    ] = "default",
    refresh: typing.Annotated[
      bool, pydantic.Field(description="Reread current content.")
    ] = False,
    materialize_missing: typing.Annotated[
      bool, pydantic.Field(description="Allow creation of missing derived information.")
    ] = True,
  ) -> str | None:
    """Read a text projection; unsupported, absent and empty are distinct."""
    ...

  @abc.abstractmethod
  async def get_label(self, *, refresh: bool = False) -> str:
    """Read a concise label for this Block."""
    ...

  async def get_existing_async(self, blocks: BlockRepository) -> Opt[BlockModel]:
    """Reconcile the exact resolver/content identity in the caller's transaction."""
    return await blocks.find_content(self._block.resolver, self._block.content)


class JSONResolver[Content: pydantic.BaseModel](
  Resolver[Content, str | bytes], rso_type=None
):
  """One JSON document is the complete solved content, without relation reads."""

  content_model: typing.ClassVar[type[pydantic.BaseModel]]
  decode_inline: typing.ClassVar[bool] = True

  def __init_subclass__(cls, rso_type: str | None, **kwargs) -> None:
    if rso_type is not None:
      base = next(parent for parent in cls.__bases__ if issubclass(parent, JSONResolver))
      cls.content_model = input_model(cls, base, getattr(cls, "content_model", None))
    super().__init_subclass__(rso_type=rso_type, **kwargs)

  @classmethod
  def decode_json(cls, raw: str | bytes) -> Content:
    return typing.cast(Content, cls.content_model.model_validate_json(raw))

  def __post_init__(self, raw_content: str | bytes | None = None) -> None:
    if self.decode_inline and raw_content is not None:
      self.set_solved_content(self.decode_json(raw_content))

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> Content:
    del materialize_missing
    return self.decode_json(await self.get_raw_content(refresh=refresh))


class DocumentResolver[Content: pydantic.BaseModel, Text: str | None](
  JSONResolver[Content], rso_type=None
):
  """Text and label are pure projections of a single stored document."""

  @abc.abstractmethod
  def text_from(self, content: Content, /) -> Text: ...

  @abc.abstractmethod
  def label_from(self, content: Content, /) -> str: ...

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> Text:
    content = await self.get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return self.text_from(content)

  async def get_label(self, *, refresh: bool = False) -> str:
    return self.label_from(
      await self.get_solved_content(refresh=refresh, materialize_missing=False)
    )
