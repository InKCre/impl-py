import typing
from typing import Optional as Opt
import datetime
import pydantic
import sqlalchemy
from sqlalchemy import event
import sqlmodel

from inkcre_core.schemas.info_base.block import BlockID

RelationID: typing.TypeAlias = int


class RelationMetadata(typing.NamedTuple):
  id: RelationID
  from_block_id: BlockID | None
  to_block_id: BlockID | None
  updated_at: datetime.datetime | None


_LEGACY_ENDPOINT_NAMES = {"from_block_id": "from_", "to_block_id": "to_"}


def normalize_relation_keywords(kwargs: dict[str, object]) -> None:
  """Accept pre-0.3.20 extension keywords without advertising them in signatures."""
  for name, old in _LEGACY_ENDPOINT_NAMES.items():
    if old in kwargs:
      if name in kwargs:
        raise TypeError(f"multiple values for {name}")
      kwargs[name] = kwargs.pop(old)


class RelationForm(sqlmodel.SQLModel):
  """Producer-owned values for creating one Relation."""

  model_config = {
    "extra": "forbid",
    "alias_generator": pydantic.AliasGenerator(
      validation_alias=lambda name: (
        pydantic.AliasChoices(name, _LEGACY_ENDPOINT_NAMES[name])
        if name in _LEGACY_ENDPOINT_NAMES
        else name
      ),
    ),
  }

  content: str = sqlmodel.Field(
    sa_column=sqlalchemy.Column(sqlalchemy.Text, nullable=False)
  )


class RelationCreateForm(RelationForm):
  """Standalone Relation creation command with persisted Block endpoints."""

  from_block_id: BlockID
  to_block_id: BlockID


class RelationModel(RelationForm, table=True):
  __tablename__ = "relations"  # type: ignore
  __table_args__ = (
    sqlalchemy.Index(
      "relations_from_id_desc_idx",
      "from_",
      sqlalchemy.desc("id"),
    ),
    sqlalchemy.Index(
      "relations_to_id_desc_idx",
      "to_",
      sqlalchemy.desc("id"),
    ),
  )

  id: Opt[RelationID] = sqlmodel.Field(
    sa_column=sqlmodel.Column(sqlmodel.Integer, primary_key=True, autoincrement=True),
    default=None,
  )
  updated_at: datetime.datetime = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(
      sqlalchemy.TIMESTAMP(timezone=True),
      server_default=sqlalchemy.text("CURRENT_TIMESTAMP"),
    ),
  )
  from_block_id: BlockID = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      "from_",
      sqlalchemy.Integer,
      sqlalchemy.ForeignKey("blocks.id", ondelete="CASCADE", onupdate="CASCADE"),
    ),
    default=0,
  )
  to_block_id: BlockID = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      "to_",
      sqlalchemy.Integer,
      sqlalchemy.ForeignKey("blocks.id", ondelete="CASCADE", onupdate="CASCADE"),
    ),
    default=0,
  )

  # Older extension wheels still read and assign these attributes.
  @property
  def from_(self) -> BlockID:
    return self.from_block_id

  @from_.setter
  def from_(self, value: BlockID) -> None:
    self.from_block_id = value

  @property
  def to_(self) -> BlockID:
    return self.to_block_id

  @to_.setter
  def to_(self, value: BlockID) -> None:
    self.to_block_id = value


@event.listens_for(RelationModel, "init")
def _legacy_row_keywords(
  target: RelationModel, args: tuple[object, ...], kwargs: dict[str, object]
) -> None:
  # Direct SQLModel table construction skips Pydantic validation aliases.
  normalize_relation_keywords(kwargs)
