import datetime
import re
import typing
from urllib.parse import SplitResult, urlsplit
import uuid

import pydantic
import sqlalchemy
import sqlalchemy.dialects.postgresql
import sqlmodel

from inkcre_core.schemas import fields
from inkcre_core.schemas.ai import JSONValue


PeerRef: typing.TypeAlias = uuid.UUID
CapabilityID: typing.TypeAlias = str
PeerProtocolID: typing.TypeAlias = str


class PeerInboundInterface(pydantic.BaseModel, extra="forbid", frozen=True):
  """One protocol-discriminated construction descriptor for a caller outbound."""

  protocol: PeerProtocolID = pydantic.Field(min_length=1)
  parameters: dict[str, JSONValue]


class PeerCapabilityAdvertisement(pydantic.BaseModel, extra="forbid", frozen=True):
  """One exact capability and its provider-owned inbound interface."""

  id: CapabilityID = pydantic.Field(min_length=1)
  inbound: PeerInboundInterface


_CAPABILITIES_ADAPTER = pydantic.TypeAdapter(tuple[PeerCapabilityAdvertisement, ...])


def normalize_capability_snapshot(
  value: object,
) -> tuple[PeerCapabilityAdvertisement, ...]:
  """Validate, de-duplicate, and deterministically order one full snapshot."""
  capabilities = _CAPABILITIES_ADAPTER.validate_python(value or ())
  ids = tuple(capability.id for capability in capabilities)
  if len(ids) != len(set(ids)):
    raise ValueError("Peer capability IDs must be unique")
  return tuple(sorted(capabilities, key=lambda capability: capability.id))


def is_peer_http_url(parts: SplitResult) -> bool:
  """Peer URLs admit neither user info nor fragments. Inbound routes may use a query."""
  # urlsplit only validates the port when it is accessed.
  try:
    _ = parts.port
  except ValueError:
    return False
  return (
    parts.scheme in {"http", "https"}
    and bool(parts.hostname)
    and not re.search(r"[\s\\@]", parts.netloc)
    and not parts.fragment
  )


def normalize_registry_origin(value: str, *, label: str = "Extension Registry URL") -> str:
  parts = urlsplit(value.strip())
  if not is_peer_http_url(parts) or parts.path not in {"", "/"} or parts.query:
    raise ValueError(f"{label} must be one HTTP(S) origin")
  return parts.geturl().removesuffix("/")


def _registry_override(value: str | None) -> str | None:
  return normalize_registry_origin(value) if value and value.strip() else None


RegistryOverride = typing.Annotated[str | None, pydantic.AfterValidator(_registry_override)]


class CorePeerConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  """impl-py-owned values stored in this Peer row's config object."""

  http_public_base_url: str | None = pydantic.Field(default=None, title="Public HTTP URL")
  extension_registry_url: RegistryOverride = pydantic.Field(
    default=None, title="Extension Registry URL"
  )

  @pydantic.field_validator("http_public_base_url")
  @classmethod
  def valid_public_http_base(cls, value: str | None) -> str | None:
    if value is None:
      return None
    parts = urlsplit(value)
    if not is_peer_http_url(parts) or parts.query:
      raise ValueError(
        "http_public_base_url must be an absolute HTTP(S) URL without "
        "credentials, query, or fragment"
      )
    return parts.geturl().rstrip("/")


class PeerModel(sqlmodel.SQLModel, table=True):
  """One equal deployment Peer with a runtime-owned capability/lease snapshot."""

  __tablename__ = "peers"  # type: ignore

  id: PeerRef = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.UUID(as_uuid=True),
      primary_key=True,
      default=uuid.uuid4,
    ),
  )
  name: str = sqlmodel.Field(sa_type=sqlalchemy.Text)
  application_version: str | None = sqlmodel.Field(default=None, sa_type=sqlalchemy.Text)
  labels: list[str] = sqlmodel.Field(
    default_factory=list,
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.ARRAY(sqlalchemy.Text),
      nullable=False,
      server_default=sqlalchemy.text("'{}'::text[]"),
    ),
  )
  config: dict[str, JSONValue] = fields.json_object()
  config_schema: dict[str, JSONValue] = fields.json_object()
  capabilities: list[dict[str, JSONValue]] = sqlmodel.Field(
    default_factory=list,
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.JSONB,
      nullable=False,
      server_default=sqlalchemy.text("'[]'::jsonb"),
    ),
  )
  lease_expires_at: datetime.datetime | None = fields.optional_timestamp()
  created_at: datetime.datetime = fields.current_timestamp()
  updated_at: datetime.datetime = fields.current_timestamp()

  def capability_snapshot(self) -> tuple[PeerCapabilityAdvertisement, ...]:
    """Validate a possibly externally edited persisted snapshot at use time."""
    return _CAPABILITIES_ADAPTER.validate_python(self.capabilities or ())
