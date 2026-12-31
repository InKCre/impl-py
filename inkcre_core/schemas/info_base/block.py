import datetime
import typing
import pydantic
import sqlalchemy
import sqlmodel
from pydantic import PrivateAttr
from typing import Optional as Opt
from inkcre_core.schemas import fields
from .storage import StorageID

ResolverType: typing.TypeAlias = str
"""Type of resolver.

Extension resolvers should follows `extensions.{extension_id}.{resolver_name}` pattern.
"""
BlockID: typing.TypeAlias = int
HydratedContent: typing.TypeAlias = str | bytes
# Use the declared serializers in every transport. Python mode retains nested bytes.
CONTENT_VALUE = pydantic.TypeAdapter(object)
MediaModality: typing.TypeAlias = typing.Literal["image", "audio", "video"]
ResolverTV = typing.TypeVar("ResolverTV", bound="ResolverType")
"""Resolver type variable"""


class FileMetadata(pydantic.BaseModel, extra="forbid", frozen=True, strict=True):
  """Optional file attributes for a block's own content."""

  filename: str | None = None
  media_type: str | None = None
  size: int | None = pydantic.Field(default=None, ge=0)
  created_at: datetime.datetime | None = None
  origin: str | None = None

  @pydantic.field_validator("created_at", mode="before")
  @classmethod
  def parse_created_at(cls, value: object) -> object:
    if isinstance(value, str):
      if "T" not in value and " " not in value:
        raise ValueError("created_at must include a date and time")
      return datetime.datetime.fromisoformat(value)
    return value

  @pydantic.model_serializer(mode="wrap")
  def serialize(self, handler: pydantic.SerializerFunctionWrapHandler):
    return {key: value for key, value in handler(self).items() if value is not None}

  def wrap(self, pointer: str) -> str:
    """Store metadata alongside an unchanged pointer in Block content."""
    return _FileContent(
      pointer=pointer, file_metadata=self.model_dump(mode="json")
    ).model_dump_json()


class _FileContent(pydantic.BaseModel, extra="forbid", strict=True):
  pointer: str
  file_metadata: dict[str, object]


class BlockMetadata(typing.NamedTuple):
  id: BlockID
  resolver: ResolverType
  storage: StorageID | None
  created_at: datetime.datetime | None
  updated_at: datetime.datetime | None


class BlockForm(sqlmodel.SQLModel):
  """Producer-owned values for creating one Block."""

  model_config = {"extra": "forbid"}

  storage: Opt[StorageID] = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(
      sqlalchemy.Integer,
      sqlalchemy.ForeignKey("storages.id", onupdate="CASCADE", ondelete="RESTRICT"),
      nullable=True,
    ),
  )
  resolver: ResolverType = sqlmodel.Field(sa_type=sqlalchemy.Text)
  content: str = sqlmodel.Field(sa_type=sqlalchemy.Text)
  """Content of the block.

  Block content stored as text in database.
  For runtime usage, use storage to get the raw content.
  """

  def _file_content(self) -> _FileContent | None:
    if self.storage is None:
      return None
    try:
      return _FileContent.model_validate_json(self.content)
    except pydantic.ValidationError:
      return None

  @property
  def file_metadata(self) -> FileMetadata | None:
    file = self._file_content()
    if file is None:
      return None
    try:
      return FileMetadata.model_validate(file.file_metadata)
    except pydantic.ValidationError:
      return None

  @property
  def filename(self) -> str | None:
    """A display name is public metadata. Never use a storage pointer as one."""
    metadata = self.file_metadata
    if metadata and metadata.filename:
      return metadata.filename.strip() or None
    return None

  @property
  def storage_pointer(self) -> str:
    file = self._file_content()
    return file.pointer if file is not None else self.content


type _Hydration = tuple[tuple[StorageID | None, str], HydratedContent]


class BlockModel(BlockForm, table=True):
  __tablename__ = "blocks"  # type: ignore
  __table_args__ = (
    sqlalchemy.Index("blocks_resolver_id_idx", "resolver", "id"),
    sqlalchemy.Index("blocks_storage_id_idx", "storage", "id"),
  )

  id: Opt[BlockID] = fields.serial_id()
  created_at: datetime.datetime = fields.current_timestamp(nullable=True)
  updated_at: datetime.datetime = fields.current_timestamp(nullable=True)

  _hydrated: _Hydration | None = PrivateAttr(default=None)

  @classmethod
  def from_form(cls, form: BlockForm) -> typing.Self:
    """Only producer fields belong on a new row, never a graph-local or persisted ID."""
    return cls(
      storage=form.storage,
      resolver=form.resolver,
      content=form.content,
    )

  def copy_for_read(self) -> "BlockModel":
    """Preserve nullable timestamps. Each call owns its ORM state and byte cache."""
    return BlockModel(**self.model_dump())

  @property
  def cached_hydrated_content(self) -> HydratedContent | None:
    """Only the original for this exact pointer on this instance, without I/O."""
    # SQLAlchemy loads rows without running the model initializer.
    cached: _Hydration | None = (self.__pydantic_private__ or {}).get("_hydrated")
    if cached is not None and cached[0] == (self.storage, self.storage_pointer):
      return cached[1]
    return None

  async def get_hydrated_content(self, *, refresh: bool = False) -> HydratedContent:
    """Return inline content or bytes loaded through the configured storage.

    The cache belongs only to this block instance. It is keyed by the persisted
    storage pointer fields and is replaced when ``refresh`` is requested.
    """
    if not refresh and (cached := self.cached_hydrated_content) is not None:
      return cached

    source = (self.storage, self.storage_pointer)
    if self.storage is None:
      hydrated_content: HydratedContent = self.content
    else:
      from inkcre_core.business.info_base.storage import StorageManager

      storage = await StorageManager.get_storage_async(self.storage)
      stored_content = await storage.get_raw_content(source[1])
      if not isinstance(stored_content, bytes):
        raise TypeError(
          f"Storage {storage.__class__.__name__} returned "
          f"{type(stored_content).__name__}; configured storage must return bytes"
        )
      hydrated_content = stored_content

    self._hydrated = source, hydrated_content
    return hydrated_content

  def release_hydrated_content(self) -> None:
    """End this instance's read cache without touching the stored object."""
    private = self.__pydantic_private__
    if private is not None:
      private.pop("_hydrated_content", None)
      private.pop("_hydrated_content_source", None)

  async def get_context_as_text(self) -> str | None:
    from inkcre_core.business.info_base.resolver import ResolverManager

    resolver = ResolverManager.get(self)
    return await resolver.get_text(materialize_missing=False)


def _block_link(block: BlockModel) -> dict[str, typing.Any]:
  """Send a navigation target, keeping the actual Block available to local readers."""
  link = block.model_dump(exclude={"content"})
  if (metadata := block.file_metadata) is not None:
    link["file_metadata"] = metadata.model_dump(mode="json")
  return link


BlockLink = typing.Annotated[BlockModel, pydantic.PlainSerializer(_block_link)]
