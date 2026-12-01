import typing
import uuid

import pydantic
import sqlalchemy
import sqlalchemy.dialects.postgresql
import sqlmodel


ExtensionName: typing.TypeAlias = str
NativeDistribution = typing.Annotated[str, pydantic.Field(min_length=1)]
EXTENSION_NAME_PATTERN = (
  r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?/"
  r"[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$"
)
EXTENSION_SEMVER_PATTERN = (
  r"^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)"
  r"(-(0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
  r"([.](0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)
ExtensionSourceRepository = typing.Annotated[
  str, pydantic.Field(pattern=r"^https://github[.]com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$")
]


class InstallExtensionCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["install"]
  extension: ExtensionName
  version: str = pydantic.Field(pattern=EXTENSION_SEMVER_PATTERN)


class SelectExtensionCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["select"]
  extension: ExtensionName
  distribution: NativeDistribution
  version: str = pydantic.Field(pattern=EXTENSION_SEMVER_PATTERN)
  source_repository: ExtensionSourceRepository | None = None


class ExtensionStatusCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["status"]
  extension: ExtensionName | None = None


class UnselectExtensionCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["unselect"]
  extension: ExtensionName


class EnableExtensionCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["enable"]
  extension: ExtensionName


class DisableExtensionCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["disable"]
  extension: ExtensionName


class PatchExtensionConfigCommand(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["patch_config"]
  extension: ExtensionName
  patch: dict[str, typing.Any]


class ExtensionPeerStatusRow(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  name: ExtensionName
  peer_id: uuid.UUID
  distribution: NativeDistribution | None
  version: str | None
  source_repository: str | None = pydantic.Field(
    default=None, exclude_if=lambda value: value is None
  )
  enabled: bool
  config_schema: dict[str, typing.Any] | None
  supported_distributions: tuple[NativeDistribution, ...]
  loaded_version: str | None
  running: bool
  restart_required: bool
  operation: str | None
  error: str | None


class ExtensionPeerStatus(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  peer_id: uuid.UUID
  supported_distributions: tuple[NativeDistribution, ...]
  extensions: tuple[ExtensionPeerStatusRow, ...]


class SelectExtensionInput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  distribution: NativeDistribution
  version: str = pydantic.Field(pattern=EXTENSION_SEMVER_PATTERN)
  source_repository: ExtensionSourceRepository | None = None


ExtensionManagementCommand: typing.TypeAlias = typing.Annotated[
  SelectExtensionCommand
  | ExtensionStatusCommand
  | UnselectExtensionCommand
  | EnableExtensionCommand
  | DisableExtensionCommand
  | PatchExtensionConfigCommand,
  pydantic.Field(discriminator="action"),
]


class ExtensionInstallation(typing.TypedDict):
  """The persisted selection and intent for one Peer."""

  distribution: str | None
  version: str
  enabled: bool
  config_schema: dict[str, typing.Any] | None
  source_repository: str | None


class ExtensionModel(sqlmodel.SQLModel, table=True):
  """Shared Extension identity, configuration, state, and Peer installations."""

  __tablename__: str = "extensions"  # type: ignore
  __table_args__ = (
    sqlalchemy.CheckConstraint(
      f"name ~ '{EXTENSION_NAME_PATTERN}'",
      name="extensions_name_canonical",
    ),
    sqlalchemy.CheckConstraint(
      "jsonb_typeof(state) = 'object'",
      name="extensions_state_object",
    ),
    sqlalchemy.CheckConstraint(
      "jsonb_typeof(installations) = 'object'",
      name="extensions_installations_object",
    ),
  )

  name: ExtensionName = sqlmodel.Field(
    sa_column=sqlalchemy.Column(sqlalchemy.Text, primary_key=True)
  )
  nickname: str | None = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(sqlalchemy.Text, nullable=True),
  )
  config: dict = sqlmodel.Field(
    default_factory=dict,
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.JSONB,
      server_default=sqlalchemy.text("'{}'::jsonb"),
      nullable=False,
    ),
  )
  state: dict = sqlmodel.Field(
    default_factory=dict,
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.JSONB,
      server_default=sqlalchemy.text("'{}'::jsonb"),
      nullable=False,
    ),
  )
  installations: dict[str, ExtensionInstallation] = sqlmodel.Field(
    default_factory=dict,
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.JSONB,
      server_default=sqlalchemy.text("'{}'::jsonb"),
      nullable=False,
    ),
  )
