import datetime
import typing
import pydantic
import sqlalchemy
import sqlmodel
from pydantic import PrivateAttr
from typing import Optional as Opt
from .storage import StorageID

ResolverType: typing.TypeAlias = str
"""Type of resolver.

Extension resolvers should follows `extensions.{extension_id}.{resolver_name}` pattern.
"""
BlockID: typing.TypeAlias = int
HydratedContent: typing.TypeAlias = str | bytes
ResolverTV = typing.TypeVar("ResolverTV", bound="ResolverType")
"""Resolver type variable"""


class FileMetadata(pydantic.BaseModel):
  """Optional file attributes for a block's own content."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True, strict=True)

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


class _FileContent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", strict=True)

  pointer: str
  file_metadata: dict[str, typing.Any]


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
  resolver: ResolverType = sqlmodel.Field(
    sa_column=sqlalchemy.Column(sqlalchemy.Text, nullable=False)
  )
  content: str = sqlmodel.Field(
    sa_column=sqlalchemy.Column(sqlalchemy.Text, nullable=False)
  )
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


class BlockModel(BlockForm, table=True):
  __tablename__ = "blocks"  # type: ignore
  __table_args__ = (
    sqlalchemy.Index("blocks_resolver_id_idx", "resolver", "id"),
    sqlalchemy.Index("blocks_storage_id_idx", "storage", "id"),
  )

  id: Opt[BlockID] = sqlmodel.Field(
    sa_column=sqlmodel.Column(sqlmodel.Integer, primary_key=True, autoincrement=True),
    default=None,
  )
  created_at: datetime.datetime = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(
      sqlalchemy.TIMESTAMP(timezone=True),
      server_default=sqlalchemy.text("CURRENT_TIMESTAMP"),
    ),
  )
  updated_at: datetime.datetime = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(
      sqlalchemy.TIMESTAMP(timezone=True),
      server_default=sqlalchemy.text("CURRENT_TIMESTAMP"),
    ),
  )

  _hydrated_content: HydratedContent | None = PrivateAttr(default=None)
  _hydrated_content_source: tuple[StorageID | None, str] | None = PrivateAttr(default=None)

  async def get_hydrated_content(self, *, refresh: bool = False) -> HydratedContent:
    """Return inline content or bytes loaded through the configured storage.

    The cache belongs only to this block instance. It is keyed by the persisted
    storage pointer fields and is replaced when ``refresh`` is requested.
    """
    source = (self.storage, self.storage_pointer)
    private_state = self.__pydantic_private__
    if private_state is None:
      private_state = {}
      object.__setattr__(self, "__pydantic_private__", private_state)
    if (
      not refresh
      and private_state.get("_hydrated_content_source") == source
      and private_state.get("_hydrated_content") is not None
    ):
      return typing.cast(HydratedContent, private_state["_hydrated_content"])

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

    private_state["_hydrated_content"] = hydrated_content
    private_state["_hydrated_content_source"] = source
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
    return await resolver.get_text()
