from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Literal
from urllib.parse import unquote, urlsplit
import uuid

import httpx


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inkcre_core.database_contract.constants import (
  ANONYMOUS_ROLE,
  AUTHENTICATOR_ROLE,
  CORE_RUNTIME_ROLE,
  INTERNAL_SCHEMA,
  JWT_AUDIENCE,
  JWT_MINIMUM_SECRET_BYTES,
  PROTOCOL_SCHEMA,
)
from app.database_contract.lifecycle import initialize
from app.database_contract.readiness import check_database_contract
from app.database_contract.roles import MINIMUM_DATABASE_PASSWORD_BYTES, RoleSecrets
from scripts.configure_peer_runtime import configure_peer_runtime
from scripts.rebind_database_url import rebind_database_url
from scripts.verify_postgrest_contract import verify as verify_postgrest


RENDER_API_BASE_URL = "https://api.render.com/v1"
DEPLOY_FAILURE_STATUSES = frozenset(
  {
    "build_failed",
    "update_failed",
    "pre_deploy_failed",
    "canceled",
    "deactivated",
  }
)
DEPLOY_SUCCESS_STATUS = "live"
SERVICE_PREFIX_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
DEPLOYMENT_PROFILE_ID = "core-py.render-neon.v1"


class RenderAPIError(RuntimeError):
  """A non-secret, actionable Render control-plane failure."""


class DeploymentInputError(ValueError):
  """A non-secret deployment input failure safe for workflow output."""


@dataclass(frozen=True)
class RenderService:
  id: str
  name: str
  url: str
  runtime: str
  plan: str
  region: str

  @classmethod
  def from_document(cls, document: dict[str, object]) -> "RenderService":
    details = document.get("serviceDetails")
    if not isinstance(details, dict):
      raise RenderAPIError("Render service response omitted serviceDetails")

    def field(source: dict[str, object], key: str) -> str:
      value = source.get(key)
      if not isinstance(value, str) or not value:
        raise RenderAPIError("Render service response omitted an identity field")
      return value

    return cls(
      id=field(document, "id"),
      name=field(document, "name"),
      url=field(details, "url"),
      runtime=field(details, "runtime"),
      plan=field(details, "plan"),
      region=field(details, "region"),
    )


def _environment_variables(environment: dict[str, str]) -> list[dict[str, str]]:
  return [{"key": key, "value": value} for key, value in sorted(environment.items())]


@dataclass(frozen=True)
class RenderServiceSpec:
  name: str
  repository: str
  branch: str
  dockerfile: str
  environment: dict[str, str]
  health_check_path: str | None = None
  region: str = "singapore"

  def document(self, owner_id: str | None = None) -> dict[str, object]:
    service_details: dict[str, object] = {
      "runtime": "docker",
      "plan": "free",
      "envSpecificDetails": {
        "dockerContext": ".",
        "dockerfilePath": self.dockerfile,
      },
    }
    if self.health_check_path is not None:
      service_details["healthCheckPath"] = self.health_check_path
    document: dict[str, object] = {
      "repo": self.repository,
      "branch": self.branch,
      "autoDeploy": "no",
      "serviceDetails": service_details,
    }
    if owner_id is not None:
      service_details["region"] = self.region
      document.update(
        type="web_service",
        name=self.name,
        ownerId=owner_id,
        envVars=_environment_variables(self.environment),
      )
    return document


@dataclass(frozen=True)
class DeploymentResult:
  commit: str
  core_service: str
  core_url: str
  postgrest_service: str
  postgrest_url: str
  peer_id: uuid.UUID

  def as_dict(self) -> dict[str, str]:
    return {**asdict(self), "peer_id": str(self.peer_id)}


@dataclass(frozen=True)
class DeploymentRequest:
  owner_id: str
  repository: str
  branch: str
  commit: str
  service_prefix: str
  migration_database_url: str
  source_database_url: str
  jwt_secret: str
  wait_seconds: float

  def validate(self) -> None:
    if not SERVICE_PREFIX_PATTERN.fullmatch(self.service_prefix):
      raise DeploymentInputError(
        "service prefix must be 3-40 lowercase letters, digits, or internal hyphens"
      )
    if not COMMIT_PATTERN.fullmatch(self.commit):
      raise DeploymentInputError("commit must be one lowercase 40-character Git SHA")
    if len(self.jwt_secret.encode()) < JWT_MINIMUM_SECRET_BYTES:
      raise DeploymentInputError(
        f"JWT_SECRET must be at least {JWT_MINIMUM_SECRET_BYTES} bytes"
      )
    if not math.isfinite(self.wait_seconds) or self.wait_seconds <= 0:
      raise DeploymentInputError("wait-seconds must be positive")


class RenderClient:
  """Small Render API boundary; it never logs response bodies or env values."""

  def __init__(
    self,
    api_key: str,
    *,
    base_url: str = RENDER_API_BASE_URL,
    transport: httpx.BaseTransport | None = None,
  ) -> None:
    if not api_key:
      raise ValueError("Render API key is required")
    self._client = httpx.Client(
      base_url=base_url,
      headers={
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
      },
      timeout=30,
      transport=transport,
    )

  def close(self) -> None:
    self._client.close()

  def __enter__(self) -> "RenderClient":
    return self

  def __exit__(self, *_args: object) -> None:
    self.close()

  def _request(
    self,
    method: Literal["GET", "POST", "PATCH", "PUT"],
    path: str,
    *,
    params: dict[str, str | int] | None = None,
    body: object = None,
  ) -> object:
    try:
      response = self._client.request(method, path, params=params, json=body)
    except httpx.HTTPError as error:
      raise RenderAPIError(f"Render {method} {path} did not complete") from error
    expected = 201 if method == "POST" else 200
    if response.status_code != expected:
      raise RenderAPIError(f"Render {method} {path} returned HTTP {response.status_code}")
    # Replacing env vars has no response payload we need.
    if method == "PUT":
      return None
    try:
      return response.json()
    except json.JSONDecodeError as error:
      raise RenderAPIError("Render returned a non-JSON control-plane response") from error

  def find_service(self, owner_id: str, name: str) -> RenderService | None:
    document = self._request(
      "GET",
      "/services",
      params={"ownerId": owner_id, "name": name, "limit": 100},
    )
    if not isinstance(document, list):
      raise RenderAPIError("Render service list response was not a list")
    matches = []
    for item in document:
      if not isinstance(item, dict) or not isinstance(item.get("service"), dict):
        raise RenderAPIError("Render service list item was malformed")
      service_document = item["service"]
      if service_document.get("name") == name:
        matches.append(RenderService.from_document(service_document))
    if len(matches) > 1:
      raise RenderAPIError(f"Render returned duplicate service name {name!r}")
    return matches[0] if matches else None

  def get_environment(self, service_id: str) -> dict[str, str]:
    environment: dict[str, str] = {}
    cursors: set[str] = set()
    params: dict[str, str | int] = {"limit": 100}
    while True:
      document = self._request(
        "GET",
        f"/services/{service_id}/env-vars",
        params=params,
      )
      if not isinstance(document, list):
        raise RenderAPIError("Render environment response was not a list")
      for item in document:
        if not isinstance(item, dict) or not isinstance(item.get("envVar"), dict):
          raise RenderAPIError("Render environment item was malformed")
        env_var = item["envVar"]
        key = env_var.get("key")
        value = env_var.get("value")
        if not isinstance(key, str) or not isinstance(value, str):
          raise RenderAPIError("Render environment item omitted key or value")
        environment[key] = value
      if len(document) < 100:
        return environment
      next_cursor = document[-1].get("cursor")
      if not isinstance(next_cursor, str) or not next_cursor or next_cursor in cursors:
        raise RenderAPIError("Render environment pagination cursor was malformed")
      cursors.add(next_cursor)
      params["cursor"] = next_cursor

  def merge_environment(self, service_id: str, environment: dict[str, str]) -> None:
    merged = self.get_environment(service_id) | environment
    self._request(
      "PUT",
      f"/services/{service_id}/env-vars",
      body=_environment_variables(merged),
    )

  def converge_service(
    self,
    owner_id: str,
    service: RenderService | None,
    spec: RenderServiceSpec,
  ) -> tuple[RenderService, str | None]:
    if service is None:
      document = self._request("POST", "/services", body=spec.document(owner_id))
      if not isinstance(document, dict) or not isinstance(document.get("service"), dict):
        raise RenderAPIError("Render create-service response was malformed")
      deploy_id = document.get("deployId")
      if deploy_id is not None and not isinstance(deploy_id, str):
        raise RenderAPIError("Render create-service deploy identity was malformed")
      return RenderService.from_document(document["service"]), deploy_id

    if service.runtime != "docker":
      raise RenderAPIError(f"Existing service {service.name!r} is not Docker-backed")
    if service.region != spec.region:
      raise RenderAPIError(
        f"Existing service {service.name!r} is in region {service.region!r}; "
        f"expected {spec.region!r}"
      )
    document = self._request(
      "PATCH",
      f"/services/{service.id}",
      body=spec.document(),
    )
    if not isinstance(document, dict):
      raise RenderAPIError("Render update-service response was malformed")
    updated = RenderService.from_document(document)
    self.merge_environment(updated.id, spec.environment)
    return updated, None

  def trigger_deploy(self, service_id: str, commit: str) -> str:
    document = self._request(
      "POST",
      f"/services/{service_id}/deploys",
      body={"commitId": commit, "clearCache": "do_not_clear"},
    )
    if not isinstance(document, dict) or not isinstance(document.get("id"), str):
      raise RenderAPIError("Render trigger-deploy response omitted the deploy identity")
    return document["id"]

  def deploy_exact_commit(
    self, service: RenderService, initial: str | None, request: DeploymentRequest
  ) -> None:
    def is_exact(deploy_id: str) -> bool:
      deadline = time.monotonic() + request.wait_seconds
      while True:
        result = self._request("GET", f"/services/{service.id}/deploys/{deploy_id}")
        if not isinstance(result, dict):
          raise RenderAPIError("Render deploy response was malformed")
        status = result.get("status")
        if status == DEPLOY_SUCCESS_STATUS:
          source = result.get("commit")
          return isinstance(source, dict) and source.get("id") == request.commit
        if status is not None and not isinstance(status, str):
          raise RenderAPIError("Render deploy response was malformed")
        if status in DEPLOY_FAILURE_STATUSES:
          raise RenderAPIError(
            f"Render deploy for {service.name!r} ended with status {status!r}"
          )
        if time.monotonic() >= deadline:
          raise RenderAPIError(f"Render deploy for {service.name!r} timed out")
        time.sleep(5)

    # Only the automatic deployment of a new service can start at the branch tip.
    if is_exact(initial or self.trigger_deploy(service.id, request.commit)):
      return
    if initial is None:
      raise RenderAPIError(
        f"Render deploy for {service.name!r} did not report the requested commit"
      )
    if not is_exact(self.trigger_deploy(service.id, request.commit)):
      raise RenderAPIError(
        f"Render deploy for {service.name!r} did not converge to the exact commit"
      )


def _database_password(url: str, expected_role: str) -> str:
  parsed = urlsplit(url)
  if unquote(parsed.username or "") != expected_role or parsed.password is None:
    raise RenderAPIError(
      f"Existing Render database URL does not belong to role {expected_role!r}"
    )
  password = unquote(parsed.password)
  if len(password.encode()) < MINIMUM_DATABASE_PASSWORD_BYTES:
    raise RenderAPIError(f"Existing password for role {expected_role!r} is too short")
  return password


def _database_coordinate(url: str) -> tuple[str, int | None, str, str]:
  parsed = urlsplit(url)
  if not parsed.hostname or not parsed.path:
    raise RenderAPIError("Database URL omitted its host or database name")
  return parsed.hostname, parsed.port, parsed.path, parsed.query


def _role_password(
  client: RenderClient,
  service: RenderService | None,
  expected_source_url: str,
  environment_key: str,
  expected_role: str,
) -> str:
  if service is None:
    return secrets.token_urlsafe(MINIMUM_DATABASE_PASSWORD_BYTES)
  environment = client.get_environment(service.id)
  if environment.get("INKCRE_DEPLOYMENT_PROFILE") != DEPLOYMENT_PROFILE_ID:
    raise RenderAPIError(
      f"Existing service {service.name!r} is not owned by this deployment profile"
    )
  database_url = environment.get(environment_key)
  if not database_url:
    raise RenderAPIError(
      f"Existing service {service.name!r} has no {environment_key}; "
      "refusing silent credential rotation"
    )
  if _database_coordinate(database_url) != _database_coordinate(expected_source_url):
    raise RenderAPIError(
      f"Existing service {service.name!r} addresses another database; "
      "refusing silent database rebind"
    )
  return _database_password(database_url, expected_role)


def _probe(endpoint: str, expected: int, label: str, wait_seconds: float) -> None:
  deadline = time.monotonic() + wait_seconds
  while True:
    try:
      if httpx.get(endpoint, timeout=15).status_code == expected:
        return
    except httpx.HTTPError:
      pass
    if time.monotonic() >= deadline:
      raise RuntimeError(f"Render {label} probe timed out")
    time.sleep(5)


def deploy_render_neon(
  client: RenderClient,
  request: DeploymentRequest,
) -> DeploymentResult:
  """Converge database, services, exact source, discovery, and probes."""
  request.validate()
  core_name = f"{request.service_prefix}-core"
  postgrest_name = f"{request.service_prefix}-postgrest"
  core_existing = client.find_service(request.owner_id, core_name)
  postgrest_existing = client.find_service(request.owner_id, postgrest_name)

  def login(
    service: RenderService | None, *, role: str, environment_key: str, scheme: str
  ) -> tuple[str, str]:
    source = request.source_database_url
    password = _role_password(client, service, source, environment_key, role)
    return password, rebind_database_url(
      source, role=role, password=password, scheme=scheme
    )

  core_password, core_database_url = login(
    core_existing,
    scheme="postgresql+psycopg",
    environment_key="DATABASE_URL",
    role=CORE_RUNTIME_ROLE,
  )
  postgrest_password, postgrest_database_url = login(
    postgrest_existing,
    scheme="postgresql",
    environment_key="PGRST_DB_URI",
    role=AUTHENTICATOR_ROLE,
  )

  previous_migration_url = os.environ.get("MIGRATION_DATABASE_URL")
  os.environ["MIGRATION_DATABASE_URL"] = request.migration_database_url
  try:
    initialize(
      "runtime",
      environment="runtime",
      secrets=RoleSecrets(
        authenticator_password=postgrest_password,
        core_runtime_password=core_password,
      ),
    )
    readiness = check_database_contract("runtime")
  finally:
    if previous_migration_url is None:
      os.environ.pop("MIGRATION_DATABASE_URL", None)
    else:
      os.environ["MIGRATION_DATABASE_URL"] = previous_migration_url
  if not readiness.ready:
    raise RuntimeError(f"database did not converge: {readiness.reason}")

  peer_id = uuid.uuid5(
    uuid.NAMESPACE_URL,
    f"render:{request.owner_id}:{core_name}",
  )

  common_environment = {
    "INKCRE_DEPLOYMENT_PROFILE": DEPLOYMENT_PROFILE_ID,
    "SOURCE_REVISION": request.commit,
  }
  core_spec = RenderServiceSpec(
    name=core_name,
    repository=request.repository,
    branch=request.branch,
    dockerfile="./Dockerfile",
    health_check_path="/readyz",
    environment={
      "DATABASE_SCALE_0": "true",
      "DATABASE_URL": core_database_url,
      "INKCRE_ENV_FILE": "",
      "JWT_SECRET": request.jwt_secret,
      "OBSRV__LOGGING_BACKEND": "none",
      "PEER_ID": str(peer_id),
      "PEER_NAME": core_name,
      "SKIP_EXTENSION_START": "0",
      **common_environment,
    },
  )
  postgrest_spec = RenderServiceSpec(
    name=postgrest_name,
    repository=request.repository,
    branch=request.branch,
    dockerfile="./Dockerfile.postgrest",
    environment={
      "PGRST_DB_ANON_ROLE": ANONYMOUS_ROLE,
      "PGRST_DB_POOL": "2",
      "PGRST_DB_PRE_REQUEST": f"{INTERNAL_SCHEMA}.check_jwt",
      "PGRST_DB_SCHEMAS": PROTOCOL_SCHEMA,
      "PGRST_DB_URI": postgrest_database_url,
      "PGRST_JWT_AUD": JWT_AUDIENCE,
      "PGRST_JWT_SECRET": request.jwt_secret,
      **common_environment,
    },
  )
  deployments = (
    client.converge_service(request.owner_id, core_existing, core_spec),
    client.converge_service(request.owner_id, postgrest_existing, postgrest_spec),
  )
  for service, initial in deployments:
    client.deploy_exact_commit(service, initial, request)
  (core, _), (postgrest, _) = deployments
  _probe(f"{core.url.rstrip('/')}/readyz", 200, "core readiness", request.wait_seconds)
  _probe(
    f"{postgrest.url.rstrip('/')}/peers?select=id&limit=1",
    401,
    "PostgREST availability",
    request.wait_seconds,
  )
  configure_peer_runtime(
    core_database_url,
    peer_id,
    core.url,
    wait_seconds=min(request.wait_seconds, 120),
  )
  verify_postgrest(
    postgrest.url,
    request.jwt_secret,
    secrets.token_urlsafe(JWT_MINIMUM_SECRET_BYTES),
  )
  return DeploymentResult(
    commit=request.commit,
    core_service=core.name,
    core_url=core.url,
    postgrest_service=postgrest.name,
    postgrest_url=postgrest.url,
    peer_id=peer_id,
  )


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser()
  parser.add_argument("--repository", required=True)
  parser.add_argument("--branch", required=True)
  parser.add_argument("--commit", required=True)
  parser.add_argument("--service-prefix", required=True)
  parser.add_argument("--wait-seconds", type=float, default=1800)
  parser.add_argument("--result-file", type=Path)
  return parser


def _required_environment(name: str) -> str:
  value = os.getenv(name, "")
  if not value:
    raise DeploymentInputError(f"{name} is required")
  return value


def main() -> int:
  args = build_parser().parse_args()
  try:
    with RenderClient(_required_environment("RENDER_API_KEY")) as client:
      result = deploy_render_neon(
        client,
        DeploymentRequest(
          owner_id=_required_environment("RENDER_OWNER_ID"),
          repository=args.repository,
          branch=args.branch,
          commit=args.commit,
          service_prefix=args.service_prefix,
          migration_database_url=_required_environment("MIGRATION_DATABASE_URL"),
          source_database_url=_required_environment("SOURCE_DATABASE_URL"),
          jwt_secret=_required_environment("JWT_SECRET"),
          wait_seconds=args.wait_seconds,
        ),
      )
  except Exception as error:
    detail = (
      str(error)
      if isinstance(error, (DeploymentInputError, RenderAPIError))
      else "unexpected deployment operation failed"
    )
    print(
      json.dumps(
        {
          "status": "error",
          "reason": "render_neon_deployment_failed",
          "error_type": type(error).__name__,
          "detail": detail,
        },
        sort_keys=True,
      ),
      file=sys.stderr,
    )
    return 1
  document = {"status": "ok", **result.as_dict()}
  output = json.dumps(document, sort_keys=True)
  if args.result_file is not None:
    args.result_file.write_text(output + "\n", encoding="utf-8")
  print(output)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
