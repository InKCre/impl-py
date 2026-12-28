from collections.abc import Callable
import os
from typing import Literal

from psycopg import Connection

from inkcre_core.libs.obsrv.database_traffic import observe_direct_connection
from migrations.settings import migration_engine

from .catalog import (
  configure_environment,
  reconcile_builtins,
  seed_development,
  truncate_development,
)
from .constants import (
  CONTRACT_FORMAT,
  CONTRACT_REVISION,
  JWT_ALGORITHM,
  JWT_AUDIENCE,
  JWT_ISSUER,
  JWT_ROLE,
  RESET_CONFIRMATION,
)
from .migration import get_repository_heads, migrate
from .protocol import protocol_document
from .roles import RoleSecrets, provision_roles
from .schema_artifact import read_schema_manifest


PROFILES = ("runtime", "development")


def _apply(
  mode: Literal["runtime", "development", "reset"],
  environment: str,
  secrets: RoleSecrets | None,
) -> None:
  """Keep migrations, roles, built-ins and development data in one transaction."""
  credentials = secrets or RoleSecrets.from_environment()
  with migration_engine().begin() as connection:
    driver = connection.connection.driver_connection
    if not isinstance(driver, Connection):
      raise TypeError("database setup requires psycopg")
    with observe_direct_connection(driver), driver.cursor() as cursor:
      if mode == "reset":
        truncate_development(cursor)
      migrate(connection)
      if mode != "reset":
        configure_environment(environment, cursor)
      provision_roles(credentials, cursor)
      reconcile_builtins(cursor)
      if mode != "runtime":
        seed_development(cursor)


def initialize(
  profile: str,
  *,
  environment: str | None = None,
  secrets: RoleSecrets | None = None,
) -> None:
  if profile == "runtime":
    selected = environment or os.getenv("INKCRE_DATABASE_ENVIRONMENT", "runtime")
    _apply("runtime", selected, secrets)
  elif profile == "development":
    _apply("development", "development", secrets)
  else:
    raise ValueError(f"unsupported initialization profile: {profile}")


def reset_development(
  confirmation: str,
  *,
  secrets: RoleSecrets | None = None,
) -> None:
  if confirmation != RESET_CONFIRMATION:
    raise ValueError(f"confirmation must be exactly {RESET_CONFIRMATION}")
  _apply("reset", "development", secrets)


def contract_document() -> dict[str, object]:
  """Return stable, non-secret contract metadata."""
  source_revision = os.getenv(
    "INKCRE_SOURCE_REVISION",
    os.getenv("HEROKU_SLUG_COMMIT", "unknown"),
  )
  return {
    "format": CONTRACT_FORMAT,
    "revision": CONTRACT_REVISION,
    "migration_heads": list(get_repository_heads()),
    "source_revision": source_revision,
    "jwt": {
      "algorithm": JWT_ALGORITHM,
      "role": JWT_ROLE,
      "issuer": JWT_ISSUER,
      "audience": JWT_AUDIENCE,
      "required_claims": ["role", "iss", "aud", "iat", "exp"],
    },
    "profiles": list(PROFILES),
    "protocol": protocol_document(),
    "commands": list(COMMANDS),
  }


OPERATIONS: dict[str, Callable[[], None]] = {
  "migrate": migrate,
  "provision-roles": lambda: provision_roles(RoleSecrets.from_environment()),
  "reconcile-builtins": reconcile_builtins,
  "seed-dev": seed_development,
}
DOCUMENTS: dict[str, Callable[[], dict[str, object]]] = {
  "contract": contract_document,
  "schema": read_schema_manifest,
}
COMMANDS = ("init", *OPERATIONS, "ready", "reset-dev", *DOCUMENTS)
