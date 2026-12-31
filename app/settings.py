import uuid
from pydantic import Field
from pydantic_settings import SettingsConfigDict

from inkcre_core.database_contract.constants import JWT_MINIMUM_SECRET_BYTES
from inkcre_core.environment import EnvironmentSettings
from inkcre_core.libs.obsrv.setting import ObsrvSetting
from migrations.settings import DatabaseURL, use_psycopg_driver


class Settings(EnvironmentSettings):
  """Application settings loaded from environment variables.

  All settings have type validation and optional defaults.
  Pydantic-settings automatically loads values from environment variables.
  """

  model_config = SettingsConfigDict(env_nested_delimiter="__")
  use_psycopg_driver = staticmethod(use_psycopg_driver)

  host: str = Field(default="0.0.0.0", description="Server host address")
  port: int = Field(default=8000, description="Server port")

  local_e5_query_directory: str | None = Field(
    default=None,
    min_length=1,
    description="Trusted query-only E5 runtime directory on this Peer",
  )
  database_url: DatabaseURL = Field(
    ...,
    description="PostgreSQL database connection URL",
  )
  database_pool_limit: int | None = Field(
    default=None,
    gt=0,
    description="Maximum simultaneous SQLAlchemy pool connections per Core process.",
  )
  database_scale_0: bool = Field(
    default=False,
    description=(
      "Set true when the database scales to zero; enables pool_pre_ping and "
      "disables LISTEN/NOTIFY assumptions"
    ),
  )
  readyz_timeout_seconds: float = Field(
    default=5.0,
    gt=0,
    allow_inf_nan=False,
    description="Total wait for the /readyz database probe",
  )

  jwt_secret: str = Field(
    ...,
    min_length=JWT_MINIMUM_SECRET_BYTES,
    description="Secret key for JWT token signing and verification",
  )
  jwt_default_lifetime_seconds: int = Field(
    default=60,
    gt=0,
    description="Default Peer JWT signing lifetime; not an admission limit",
  )
  twitter_x_monkey_jwt_lifetime_seconds: int = Field(
    default=7 * 24 * 60 * 60,
    gt=0,
    description="Signing lifetime for the Twitter x-monkey session and its renewal",
  )

  obsrv: ObsrvSetting = Field(default_factory=ObsrvSetting)

  peer_id: uuid.UUID = Field(
    default_factory=uuid.uuid4,
    description="Unique identifier for this Peer instance (UUID v4)",
  )
  peer_name: str = Field(
    default="core-py",
    description="Human-readable name for this Peer instance",
  )
  scheduler_on_demand: bool = Field(
    default=False,
    description="Allow idle background work and this Peer's route lease to sleep.",
  )
  peer_lease_ttl_seconds: int = Field(default=90, gt=0)
  peer_lease_renew_interval_seconds: int = Field(
    default=30,
    ge=0,
    description="Seconds between automatic Peer lease renewals. Use 0 to disable them.",
  )
  peer_http_timeout_seconds: float = Field(default=30, gt=0)

  semantic_retrieval_maintenance_interval_seconds: int = Field(default=60, ge=0)
  semantic_retrieval_maintenance_max_embeddings: int = Field(default=100, gt=0)
  semantic_retrieval_maintenance_batch_size: int = Field(default=20, gt=0)
  semantic_retrieval_maintenance_scan_page_size: int = Field(default=100, gt=0)

  lexical_maintenance_interval_seconds: int = Field(
    default=60,
    ge=0,
    description="Seconds between automatic lexical sweeps. Use 0 to disable.",
  )

  extension_registry_url: str = Field(
    default="https://registry.inkcre.dev",
    description="Public Extension Registry origin used for install and new enable",
  )
  extension_registry_timeout_seconds: float = Field(
    default=5.0,
    gt=0,
    le=30,
    description="Bounded timeout for public Extension Registry requests",
  )


def get_settings() -> Settings:
  return Settings.from_environment()


settings = get_settings()
