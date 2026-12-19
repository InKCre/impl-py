import datetime
import typing
import pydantic
import sqlalchemy
import sqlalchemy.dialects.postgresql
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


class FileMetadataType(sqlalchemy.TypeDecorator):
  """Round-trip validated file metadata through nullable PostgreSQL JSONB."""

  impl = sqlalchemy.dialects.postgresql.JSONB(none_as_null=True)
  cache_ok = True

  def process_bind_param(self, value, dialect):
    if value is None:
      return None
    return FileMetadata.model_validate(value).model_dump(mode="json") or None

  def process_result_value(self, value, dialect):
    return FileMetadata.model_validate(value) if value is not None else None


class BlockMetadata(typing.NamedTuple):
  id: BlockID
  resolver: ResolverType
  storage: StorageID | None
  created_at: datetime.datetime | None
  updated_at: datetime.datetime | None
  file_metadata: FileMetadata | None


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
  file_metadata: FileMetadata | None = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(FileMetadataType(), nullable=True),
  )

  @pydantic.model_serializer(mode="wrap")
  def serialize(self, handler: pydantic.SerializerFunctionWrapHandler):
    result = handler(self)
    if not result.get("file_metadata"):
      result.pop("file_metadata", None)
    return result


class BlockModel(BlockForm, table=True):
  __tablename__ = "blocks"  # type: ignore
  __table_args__ = (
    sqlalchemy.Index("blocks_resolver_id_idx", "resolver", "id"),
    sqlalchemy.Index("blocks_storage_id_idx", "storage", "id"),
    sqlalchemy.Index(
      "blocks_file_origin_idx",
      sqlalchemy.text("(file_metadata ->> 'origin')"),
      postgresql_where=sqlalchemy.text("file_metadata IS NOT NULL"),
    ),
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

  @classmethod
  def from_form(cls, form: BlockForm) -> typing.Self:
    """Only producer fields belong on a new row, never a graph-local or persisted ID."""
    return cls(
      storage=form.storage,
      resolver=form.resolver,
      content=form.content,
      file_metadata=form.file_metadata,
    )

  async def get_hydrated_content(self, *, refresh: bool = False) -> HydratedContent:
    """Return inline content or bytes loaded through the configured storage.

    The cache belongs only to this block instance. It is keyed by the persisted
    storage pointer fields and is replaced when ``refresh`` is requested.
    """
    source = (self.storage, self.content)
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
      stored_content = await storage.get_raw_content(self.content)
      if not isinstance(stored_content, bytes):
        raise TypeError(
          f"Storage {storage.__class__.__name__} returned "
          f"{type(stored_content).__name__}; configured storage must return bytes"
        )
      hydrated_content = stored_content

    private_state["_hydrated_content"] = hydrated_content
    private_state["_hydrated_content_source"] = source
    return hydrated_content

  async def get_context_as_text(self) -> str | None:
    from inkcre_core.business.info_base.resolver import ResolverManager

    resolver = ResolverManager.get(self)
    return await resolver.get_text()
