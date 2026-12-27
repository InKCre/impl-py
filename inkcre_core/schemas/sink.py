import typing
import uuid

import pydantic
import sqlalchemy
import sqlalchemy.dialects.postgresql
import sqlmodel

from inkcre_core.schemas import fields


SinkTypeID: typing.TypeAlias = str
SinkID: typing.TypeAlias = int


class SinkTypeModel(sqlmodel.SQLModel, table=True):
  __tablename__ = "sink_types"  # type: ignore

  id: SinkTypeID = sqlmodel.Field(primary_key=True, sa_type=sqlalchemy.Text)
  description: str = sqlmodel.Field(sa_type=sqlalchemy.Text)
  config_schema: dict[str, typing.Any] = fields.json_object()


class SinkModel(sqlmodel.SQLModel, table=True):
  __tablename__ = "sinks"  # type: ignore

  id: SinkID | None = fields.bigint_identity()
  type: SinkTypeID = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      sqlalchemy.Text,
      sqlalchemy.ForeignKey("sink_types.id", onupdate="CASCADE", ondelete="RESTRICT"),
      nullable=False,
    )
  )
  nickname: str | None = sqlmodel.Field(default=None, sa_type=sqlalchemy.Text)
  config: dict[str, typing.Any] = fields.json_object()
  enabled: list[uuid.UUID] = sqlmodel.Field(
    default_factory=list,
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.ARRAY(
        sqlalchemy.dialects.postgresql.UUID(as_uuid=True)
      ),
      nullable=False,
      server_default=sqlalchemy.text("'{}'::uuid[]"),
    ),
  )


class SinkCreateForm(pydantic.BaseModel, extra="forbid", frozen=True):
  type: SinkTypeID
  nickname: str | None = None
  config: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
