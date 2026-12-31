import uuid
import typing
import pydantic

CONFIG_KEY = "inkcre.observability"
CONFIG_SCHEMA = "inkcre.observability.v1"


def _credential_free_url(value: pydantic.AnyHttpUrl | None):
  if value is not None and (
    value.username or value.password or value.query or value.fragment
  ):
    raise ValueError("observability URLs cannot contain credentials, queries or fragments")
  return value


class TelemetryEndpoints(pydantic.BaseModel, extra="forbid"):
  """Complete OTLP/HTTP destinations; authentication stays in local runtime config."""

  traces: pydantic.AnyHttpUrl | None = None
  logs: pydantic.AnyHttpUrl | None = None
  metrics: pydantic.AnyHttpUrl | None = None

  _urls = pydantic.field_validator("traces", "logs", "metrics")(_credential_free_url)


class ObservabilityConfig(pydantic.BaseModel, extra="forbid"):
  """Stable deployment identity and optional metadata-only diagnostic destinations."""

  deployment_id: uuid.UUID
  otlp_http_endpoints: TelemetryEndpoints | None = None
  diagnostics_url: pydantic.AnyHttpUrl | None = None

  _url = pydantic.field_validator("diagnostics_url")(_credential_free_url)


BACKEND_CONFIG_KEY = "inkcre.observability.backend"
BACKEND_CONFIG_SCHEMA = "inkcre.observability.backend.v1"


class ObservabilityBackendConfig(pydantic.BaseModel, extra="forbid"):
  """Non-secret deployment selection; external credentials remain Peer-local."""

  backend: typing.Literal["postgresql", "loki"] = "postgresql"
