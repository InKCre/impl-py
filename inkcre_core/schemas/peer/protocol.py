import re
import typing
from urllib.parse import urlsplit

import pydantic

from inkcre_core.schemas.ai import JSONValue
from .main import (
  CapabilityID,
  PeerCapabilityAdvertisement,
  PeerInboundInterface,
  is_peer_http_url,
)


PEER_HTTP_PROTOCOL = "core.peer.protocol.http.v1"
PEER_EXECUTION_HEADER = "InkCre-Peer-Execution"
PEER_NOT_EXECUTED = "not-executed"

_HTTP_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


def _normalized_multimap(value: object) -> dict[str, tuple[str, ...]]:
  if value is None:
    return {}
  if not isinstance(value, dict):
    raise ValueError("normalized map must be an object")
  normalized: dict[str, tuple[str, ...]] = {}
  for raw_name, raw_values in value.items():
    if not isinstance(raw_name, str) or not raw_name:
      raise ValueError("normalized map names must be non-empty strings")
    name = raw_name.lower()
    if name in normalized:
      raise ValueError(f"normalized map contains duplicate name: {name}")
    if not isinstance(raw_values, (list, tuple)) or not all(
      isinstance(item, str) for item in raw_values
    ):
      raise ValueError("normalized map values must be string arrays")
    normalized[name] = tuple(raw_values)
  return normalized


_Multimap = typing.Annotated[
  dict[str, tuple[str, ...]], pydantic.BeforeValidator(_normalized_multimap)
]


class PeerProtocolRequest(pydantic.BaseModel, extra="forbid", frozen=True):
  """One protocol payload; query, headers, and JSON body may coexist."""

  query: _Multimap = pydantic.Field(default_factory=dict)
  headers: _Multimap = pydantic.Field(default_factory=dict)
  body: JSONValue = None


class PeerProtocolResponse(pydantic.BaseModel, extra="forbid", frozen=True):
  """One executed HTTP response projected back into the normalized protocol."""

  status: int = pydantic.Field(ge=100, le=599)
  headers: _Multimap = pydantic.Field(default_factory=dict)
  body: JSONValue = None


class PeerHTTPInboundParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  """Static parameters published by one HTTP business inbound."""

  method: str
  url: str

  @pydantic.field_validator("method")
  @classmethod
  def valid_method(cls, value: str) -> str:
    method = value.upper()
    if not _HTTP_TOKEN.fullmatch(method):
      raise ValueError("HTTP method must be one valid token")
    return method

  @pydantic.field_validator("url")
  @classmethod
  def valid_absolute_url(cls, value: str) -> str:
    if not is_peer_http_url(urlsplit(value)):
      raise ValueError(
        "Peer HTTP inbound URL must be absolute HTTP(S) without credentials or fragment"
      )
    return value

  def advertise(self, capability: CapabilityID) -> PeerCapabilityAdvertisement:
    return PeerCapabilityAdvertisement(
      id=capability,
      inbound=PeerInboundInterface(
        protocol=PEER_HTTP_PROTOCOL, parameters=self.model_dump(mode="json")
      ),
    )
