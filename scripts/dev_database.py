"""Own one worktree-scoped development database runtime and its access descriptor."""

from collections.abc import Mapping
import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
import argparse
import json
import re
import shutil
import subprocess
import sys
import time


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.dev_database_provider import (
  DatabaseProvider,
  ProviderDiagnostics,
  available_port,
  close_database_access,
  control_socket,
  database_access_ready,
  diagnose_database_provider,
  iter_build_context_files,
  open_database_access,
  resolve_database_provider,
  ComposeProject,
  write_runtime_file,
)


STATE_FORMAT = 1
PROFILE_FORMAT = 1
OWNER_REPOSITORY = "InKCre/impl-py"
DEVELOPMENT_PEER_ID = "00000000-0000-4000-8000-000000000002"
INSTANCE_PATTERN = re.compile(r"^[a-f0-9]{16}$")


def _stable_json(value: Any) -> str:
  return f"{json.dumps(value, indent=2, sort_keys=True)}\n"


def _validate_instance(instance: str) -> str:
  if INSTANCE_PATTERN.fullmatch(instance) is None:
    raise ValueError("database runtime identity must be one SVC worktree instance")
  return instance


def _runtime_directory(instance: str) -> Path:
  return PROJECT_ROOT / ".runtime" / "database" / _validate_instance(instance)


def _project_name(instance: str) -> str:
  return f"inkcre-core-py-{_validate_instance(instance)}"


def _local_secret(instance: str, purpose: str) -> str:
  return sha256(f"inkcre-core-py/{instance}/{purpose}".encode()).hexdigest()


def _source_revision() -> str:
  result = subprocess.run(
    ("git", "rev-parse", "HEAD"),
    cwd=PROJECT_ROOT,
    check=True,
    capture_output=True,
    text=True,
  )
  return result.stdout.strip()


def _source_fingerprint(context: Path | None = None) -> str:
  """Hash the same bytes we stage for Docker, without exposing the worktree."""
  digest = sha256()
  runtime_paths = [PROJECT_ROOT / "docker-compose.yml", *iter_build_context_files()]
  for path in sorted(runtime_paths):
    relative_path = path.relative_to(PROJECT_ROOT)
    digest.update(str(relative_path).encode())
    digest.update(b"\0")
    content = path.read_bytes()
    if context is not None and relative_path != Path("docker-compose.yml"):
      target = context / relative_path
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_bytes(content)
      shutil.copymode(path, target)
    digest.update(content)
    digest.update(b"\0")
  return digest.hexdigest()


def _refresh_artifact_state(state: dict[str, Any], context: Path) -> None:
  from app.database_contract.readiness import get_repository_heads
  from inkcre_core.database_contract.constants import CONTRACT_REVISION

  source_revision = _source_revision()
  state["contract_revision"] = CONTRACT_REVISION
  state["migration_head"] = get_repository_heads()[0]
  state["source_revision"] = source_revision
  source_fingerprint = _source_fingerprint(context)
  state["source_fingerprint"] = source_fingerprint
  state["core_image"] = (
    f"inkcre-core-py-development:{state['identity']}-{source_revision[:12]}-{source_fingerprint}"
  )


def _provider_from_state(state: Mapping[str, Any]) -> DatabaseProvider:
  provider = state.get("provider")
  if not isinstance(provider, dict):
    raise ValueError("database runtime provider is missing")
  return DatabaseProvider(
    kind=str(provider.get("kind", "")),
    target=provider.get("target"),
    docker_bin=provider.get("docker_bin"),
    forward_host=provider.get("forward_host"),
  )


def _provenance(state: Mapping[str, Any]) -> dict[str, str]:
  return {
    "instance": state["identity"],
    "owner_repository": OWNER_REPOSITORY,
    "compose_project": state["project"],
    "docker_daemon_id": state["docker"]["daemon_id"],
    "source_revision": state["source_revision"],
    "source_fingerprint": state["source_fingerprint"],
  }


def _profile(state: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "format": PROFILE_FORMAT,
    "environment": "development",
    "database_contract": {
      "revision": state["contract_revision"],
      "migration_head": state["migration_head"],
      "protocol_schema": "inkcre",
    },
    "runtime": _provenance(state),
    "core": {
      "peer_id": DEVELOPMENT_PEER_ID,
      "url": state["urls"]["core"],
    },
    "postgrest": {
      "anonymous_access": "deny",
      "database_role": "authenticator",
      "url": state["urls"]["postgrest"],
    },
    "jwt": {
      "algorithm": "HS256",
      "role": "authenticated",
      "issuer": "inkcre-peer",
      "audience": "inkcre-api",
      "required_claims": ["role", "iss", "aud", "iat", "exp"],
    },
  }


def _configure_compose(
  state: Mapping[str, Any], credentials: Mapping[str, Any], context: Path
) -> ComposeProject:
  published_ports = (
    state["local_ports"]
    if state["provider"]["kind"] == "local"
    else {"postgres": 0, "core": 0, "postgrest": 0}
  )
  environment = {
    "INKCRE_BUILD_CONTEXT": str(context),
    "INKCRE_CORE_IMAGE": state["core_image"],
    "INKCRE_SOURCE_REVISION": state["source_revision"],
    "POSTGRES_DB": "inkcre",
    "POSTGRES_USER": "postgres",
    "POSTGRES_PORT": str(published_ports["postgres"]),
    "CORE_PORT": str(published_ports["core"]),
    "POSTGREST_PORT": str(published_ports["postgrest"]),
    **{name: str(value) for name, value in credentials.items() if name != "format"},
  }

  project = _project(state)
  project.configure(environment)
  return project


def _read_json(path: Path) -> dict[str, Any]:
  value = json.loads(path.read_text())
  if not isinstance(value, dict):
    raise ValueError(f"{path.name} must contain a JSON object")
  return value


def _read_state(instance: str) -> dict[str, Any]:
  state = _read_json(_runtime_directory(instance) / "runtime.json")
  if (
    state.get("format") != STATE_FORMAT
    or state.get("identity") != instance
    or state.get("project") != _project_name(instance)
    or state.get("profile") != "development"
  ):
    raise ValueError(
      f"Check the runtime identity and Compose project in {_runtime_directory(instance)}"
    )
  if state.get("owner_repository") != OWNER_REPOSITORY:
    raise ValueError(f"database runtime {instance} belongs to another repository")
  tunnel = state.get("tunnel")
  if not isinstance(tunnel, dict) or (
    (saved := tunnel.get("control_socket")) is not None
    and saved != str(control_socket(instance))
  ):
    raise ValueError(f"Check SSH tunnel ownership for database runtime {instance}")
  return state


def _new_state(
  instance: str,
  provider: DatabaseProvider,
  diagnostics: ProviderDiagnostics,
) -> tuple[dict[str, Any], dict[str, str | int]]:
  local_ports = {
    "postgres": available_port(),
    "core": available_port(),
    "postgrest": available_port(),
  }
  state: dict[str, Any] = {
    "format": STATE_FORMAT,
    "identity": instance,
    "owner_repository": OWNER_REPOSITORY,
    "project": _project_name(instance),
    "provider": provider.as_dict(),
    "docker": diagnostics.as_dict(),
    "converging": False,
    "profile": "development",
    "local_ports": local_ports,
    "remote_ports": None,
    "urls": {
      "core": f"http://127.0.0.1:{local_ports['core']}/",
      "postgrest": f"http://127.0.0.1:{local_ports['postgrest']}/",
    },
    "tunnel": {"control_socket": None},
  }
  credentials: dict[str, str | int] = {
    "format": 1,
    "JWT_SECRET": _local_secret(instance, "jwt"),
    "POSTGRES_PASSWORD": _local_secret(instance, "postgres"),
    "CORE_DATABASE_PASSWORD": _local_secret(instance, "core-role"),
    "POSTGREST_DATABASE_PASSWORD": _local_secret(instance, "postgrest-role"),
  }
  return state, credentials


def _project(state: Mapping[str, Any]) -> ComposeProject:
  return ComposeProject(
    _provider_from_state(state),
    state["project"],
    _runtime_directory(state["identity"]) / "compose.env",
  )


def _fetch_status(url: str, expected: set[int], timeout: float = 3) -> bool:
  try:
    with urlopen(url, timeout=timeout) as response:
      return response.status in expected
  except HTTPError as error:
    return error.code in expected
  except (OSError, URLError):
    return False


def _runtime_is_ready(state: Mapping[str, Any]) -> bool:
  provider = _provider_from_state(state)
  if not database_access_ready(provider, state["tunnel"].get("control_socket")):
    return False
  return _fetch_status(f"{state['urls']['core']}readyz", {200}) and _fetch_status(
    str(state["urls"]["postgrest"]),
    {401},
  )


def _wait_for_runtime(state: Mapping[str, Any], timeout: int = 180) -> None:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if _runtime_is_ready(state):
      return
    time.sleep(0.75)
  raise TimeoutError(f"database runtime {state['identity']} did not become ready")


def _peer_snapshot_ready(peer: Mapping[str, Any], core_url: str) -> bool:
  from scripts.configure_peer_runtime import (
    DEVELOPMENT_CAPABILITIES,
    expected_capability_snapshot,
    published_capabilities,
  )

  expires = peer.get("lease_expires_at")
  if not isinstance(expires, str):
    return False
  try:
    lease = datetime.datetime.fromisoformat(expires.replace("Z", "+00:00"))
  except ValueError:
    return False
  if lease.tzinfo is None or lease <= datetime.datetime.now(datetime.UTC):
    return False
  # Development tolerates extra metadata. The deployed profile checks exact records.
  published = published_capabilities(peer.get("capabilities")) or {}
  for item in expected_capability_snapshot(core_url, DEVELOPMENT_CAPABILITIES):
    inbound = published.get(item["id"], {}).get("inbound")
    if not isinstance(inbound, dict) or any(
      inbound.get(k) != v for k, v in item["inbound"].items()
    ):
      return False
  return True


def _configure_peer_advertisement(
  state: Mapping[str, Any],
  credentials: Mapping[str, Any],
  timeout: int = 40,
) -> None:
  import httpx

  from inkcre_core.auth import create_peer_jwt

  core_url = str(state["urls"]["core"])
  base_url = core_url.rstrip("/")
  peer = {"id": f"eq.{DEVELOPMENT_PEER_ID}"}
  fields = "config,updated_at,capabilities,lease_expires_at"
  deadline = time.monotonic() + timeout
  token = create_peer_jwt(str(credentials["JWT_SECRET"]))
  try:
    with httpx.Client(
      base_url=state["urls"]["postgrest"],
      headers={"Authorization": f"Bearer {token}"},
      trust_env=False,
      timeout=5,
    ) as client:
      while time.monotonic() < deadline:
        response = client.get("peers", params={**peer, "select": fields})
        rows = response.raise_for_status().json()
        if len(rows) != 1:
          raise RuntimeError("core Peer registration is missing")
        row = rows[0]
        config = row["config"]
        if not isinstance(config, dict):
          raise RuntimeError("core Peer config must be a JSON object")
        if config.get("http_public_base_url") != base_url:
          # Re-read after a concurrent edit or lease renewal instead of replacing it.
          client.patch(
            "peers",
            params={**peer, "updated_at": f"eq.{row['updated_at']}"},
            headers={"Content-Profile": "inkcre"},
            json={"config": {**config, "http_public_base_url": base_url}},
          ).raise_for_status()
        elif _peer_snapshot_ready(row, core_url):
          return
        time.sleep(0.25)
  except httpx.HTTPError as error:
    raise RuntimeError(
      f"Could not configure development Peer via PostgREST. {error}"
    ) from error
  raise TimeoutError("core Peer did not publish the expected development capabilities")


def _database(project: ComposeProject, *args: str, timeout: int) -> str:
  return project.run(
    "run",
    "--rm",
    "--no-deps",
    "init",
    "python",
    "scripts/container.py",
    "db",
    *args,
    timeout=timeout,
  )


def _readiness(state: Mapping[str, Any]) -> dict[str, Any]:
  result = json.loads(
    _database(_project(state), "ready", "--profile", "development", "--json", timeout=45)
  )
  if not isinstance(result, dict):
    raise RuntimeError("database readiness returned an invalid payload")
  return {**result, "runtime": _provenance(state)}


def _describe_instance(instance: str) -> dict[str, Any]:
  directory = _runtime_directory(instance)
  return {
    "instance": instance,
    "worktree": str(PROJECT_ROOT),
    "checkout_revision": _source_revision(),
    "runtime_file": str(directory / "runtime.json"),
    "stop_command": ["svc", "dev", "down", "database", "--workspace", str(PROJECT_ROOT)],
    "stop_data_effect": "deletes the development database volume",
  }


def _diagnose_provider(provider: DatabaseProvider, sources: Mapping[str, str]):
  try:
    return diagnose_database_provider(provider)
  except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
    source = sources["INKCRE_DATABASE_PROVIDER"]
    raise RuntimeError(
      f"Selected {provider.kind} database provider from {source}: {error}. "
      "Check Docker Compose for the selected provider or configure "
      "INKCRE_DATABASE_* in .svc.env.local."
    ) from error


def _owned_state(instance: str) -> tuple[dict[str, Any], dict[str, str]]:
  """Check ownership before using credentials or running Compose."""
  state = _read_state(instance)
  provider, sources = resolve_database_provider()
  if _provider_from_state(state) != provider:
    raise RuntimeError(
      f"database runtime {instance} belongs to another provider. "
      "Restore the original INKCRE_DATABASE_* settings in .svc.env.local."
    )
  saved = state.get("docker")
  current = _diagnose_provider(provider, sources)
  if not isinstance(saved, dict) or saved.get("daemon_id") != current.daemon_id:
    raise RuntimeError(
      f"Docker daemon for database runtime {instance} has changed. "
      "Restore the original Docker context or SSH target before continuing."
    )
  state["docker"] = current.as_dict()
  return state, sources


def _save_runtime(state: dict[str, Any], *, converging: bool) -> None:
  state["converging"] = converging
  directory = _runtime_directory(state["identity"])
  write_runtime_file(directory / "runtime.json", _stable_json(state))


def _expose_runtime(
  project: ComposeProject, state: dict[str, Any], credentials: Mapping[str, Any]
) -> dict[str, Any]:
  """Reconnect the published ports and wait for this Core to advertise them."""
  instance = state["identity"]
  directory = _runtime_directory(instance)
  remote_ports = {
    "postgres": project.port("postgres", 5432),
    "core": project.port("core", 8000),
    "postgrest": project.port("postgrest", 3000),
  }
  if project.provider.kind == "local":
    state["local_ports"] = remote_ports
  state["urls"] = {
    name: f"http://127.0.0.1:{state['local_ports'][name]}/"
    for name in ("core", "postgrest")
  }
  state["tunnel"]["control_socket"] = open_database_access(
    project.provider,
    instance,
    state["local_ports"],
    remote_ports,
    state["tunnel"].get("control_socket")
    if state.get("remote_ports") == remote_ports
    else None,
  )
  state["remote_ports"] = remote_ports
  _save_runtime(state, converging=True)
  print("Verifying Core, PostgREST and Peer capabilities", file=sys.stderr)
  _wait_for_runtime(state)
  _configure_peer_advertisement(state, credentials)
  readiness = _readiness(state)
  if readiness.get("status") != "ok":
    raise RuntimeError("development database contract readiness failed")
  write_runtime_file(directory / "readiness.json", _stable_json(readiness))
  write_runtime_file(directory / "profile.json", _stable_json(_profile(state)))
  _save_runtime(state, converging=False)
  return readiness


def ensure(instance: str) -> dict[str, Any]:
  """Create or converge the exact runtime owned by this core-py worktree."""
  instance = _validate_instance(instance)
  directory = _runtime_directory(instance)
  if (directory / "runtime.json").is_file():
    state, sources = _owned_state(instance)
    credentials = _read_json(directory / "credential.json")
  else:
    configured_provider, sources = resolve_database_provider()
    diagnostics = _diagnose_provider(configured_provider, sources)
    state, credentials = _new_state(instance, configured_provider, diagnostics)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_runtime_file(directory / "credential.json", _stable_json(credentials))

  with TemporaryDirectory(prefix="inkcre-core-") as build_dir:
    context = Path(build_dir)
    _refresh_artifact_state(state, context)
    _save_runtime(state, converging=True)
    project = _configure_compose(state, credentials, context)
    print(
      f"Building and starting {project.name} ({project.provider.kind})", file=sys.stderr
    )
    project.run(
      "up",
      "--build",
      "--detach",
      "--remove-orphans",
      "postgres",
      "init",
      "core",
      "postgrest",
      timeout=600,
    )
  _expose_runtime(project, state, credentials)
  return {
    "status": "ok",
    "runtime": state,
    "profile": str(directory / "profile.json"),
    "credential": str(directory / "credential.json"),
    "readiness": str(directory / "readiness.json"),
    "selection": {
      **_describe_instance(instance),
      "provider": project.provider.kind,
      "configuration_sources": sources,
    },
  }


def status(instance: str, *, probe: bool = False) -> tuple[int, dict[str, Any]]:
  """Report instance provenance without starting or taking over a runtime."""
  selection = _describe_instance(instance)
  result: dict[str, Any] = {
    "status": "error",
    "ready": False,
    "source_matches": False,
    "provider_matches": False,
    "converged": False,
    "runtime": {"instance": instance, "owner_repository": OWNER_REPOSITORY},
    "selection": selection,
  }
  try:
    configured_provider, sources = resolve_database_provider()
    selection.update(provider=configured_provider.kind, configuration_sources=sources)
    state = _read_state(instance)
    provider_matches = _provider_from_state(state) == configured_provider
    source_matches = state.get("source_fingerprint") == _source_fingerprint()
    ready = provider_matches and _runtime_is_ready(state)
    converged = not state.get("converging", False)
    result.update(
      status="ok" if ready and source_matches and converged else "error",
      ready=ready,
      source_matches=source_matches,
      provider_matches=provider_matches,
      converged=converged,
      runtime=state,
      profile=str(_runtime_directory(instance) / "profile.json"),
    )
    if not provider_matches:
      result["reason"] = (
        "Configured provider differs from the running instance. "
        "Check selection.configuration_sources and .svc.env.local."
      )
    elif not source_matches:
      result["reason"] = (
        "Core source changed. Run pdm run dev:database ensure to update it in place."
      )
    elif not converged:
      result["reason"] = (
        "Runtime setup has not finished. If interrupted, retry pdm run dev:database ensure."
      )
    elif not ready:
      result["reason"] = "Core or PostgREST is not reachable on the runtime endpoints"
  except FileNotFoundError:
    result["reason"] = "runtime files are missing; run svc dev up database --workspace ."
  except (ValueError, RuntimeError) as error:
    result["reason"] = str(error)
  return (0 if result["status"] == "ok" or not probe else 1), result


def reset(instance: str, confirmed: bool) -> dict[str, Any]:
  """Reset only this owner-controlled development database."""
  if not confirmed:
    raise ValueError("reset requires --yes")
  state, _ = _owned_state(_validate_instance(instance))
  credentials = _read_json(_runtime_directory(instance) / "credential.json")
  project = _project(state)
  _save_runtime(state, converging=True)
  # Reset removes the serving Peer as well as application data. Stop writers
  # first, then register a fresh Core against the same volume and image.
  project.run("stop", "core", "postgrest")
  _database(project, "reset-dev", "--confirm", "reset-development-data", timeout=120)
  project.run("up", "--detach", "--no-build", "--no-deps", "core", "postgrest")
  return _expose_runtime(project, state, credentials)


def stop(instance: str) -> dict[str, Any]:
  """Remove only the exact Compose project, volume, state, and tunnel."""
  instance = _validate_instance(instance)
  state, _ = _owned_state(instance)
  project = _project(state)
  try:
    project.run("down", "--volumes", "--remove-orphans")
  finally:
    close_database_access(project.provider, state["tunnel"].get("control_socket"))
  shutil.rmtree(_runtime_directory(instance))
  return {
    "status": "ok",
    "removed": {
      "instance": instance,
      "owner_repository": OWNER_REPOSITORY,
      "compose_project": state["project"],
      "docker_daemon_id": state["docker"]["daemon_id"],
    },
  }


def _svc_instance() -> str:
  for command, valid_codes in (
    (("status", str(PROJECT_ROOT)), (0, 3)),
    (("dev", "identity", "--repo", str(PROJECT_ROOT)), (0,)),
  ):
    try:
      result = subprocess.run(  # noqa: S603
        ("svc", *command, "--json"),
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
      )
    except FileNotFoundError as error:
      raise RuntimeError(
        "SVC is required to select this worktree's database instance; "
        "see https://github.com/xiaoland/svc or pass the known instance ID for status."
      ) from error
    if result.returncode in valid_codes:
      try:
        return _validate_instance(json.loads(result.stdout)["workspace"]["instance"])
      except (KeyError, TypeError, ValueError):
        continue
  raise RuntimeError(
    "SVC could not determine this worktree's instance. Run svc status . --json."
  )


def _parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
    "command",
    choices=("ensure", "probe", "ready", "reset", "status", "stop"),
  )
  parser.add_argument("instance", nargs="?")
  parser.add_argument("--yes", action="store_true")
  return parser


def _single_runtime_instance() -> str | None:
  root = PROJECT_ROOT / ".runtime" / "database"
  if not root.is_dir():
    return None
  candidates = [
    entry.name
    for entry in root.iterdir()
    if entry.is_dir()
    and INSTANCE_PATTERN.fullmatch(entry.name) is not None
    and (entry / "runtime.json").is_file()
  ]
  return candidates[0] if len(candidates) == 1 else None


def _change(command: str, instance: str, confirmed: bool) -> dict[str, Any]:
  # SVC runs the read-only probe with system Python, outside the dev environment.
  from filelock import FileLock, Timeout

  # Keep the lock outside the directory removed by stop.
  lock = _runtime_directory(instance).with_suffix(".lock")
  try:
    with FileLock(lock, timeout=0):
      if command == "ensure":
        return ensure(instance)
      if command == "stop":
        return stop(instance)
      if command == "reset":
        return reset(instance, confirmed)
      raise ValueError(f"Unknown database operation: {command}")
  except Timeout as error:
    raise RuntimeError(
      f"An operation is in progress for {instance}. Check pdm run dev:database status."
    ) from error


def main(argv: list[str] | None = None) -> int:
  """Execute the development runtime owner command surface."""
  arguments = _parser().parse_args(argv)
  try:
    raw_instance = arguments.instance
    if raw_instance is None and arguments.command == "probe":
      raw_instance = _single_runtime_instance()
    instance = _validate_instance(_svc_instance() if raw_instance is None else raw_instance)
    if arguments.command in ("probe", "status"):
      exit_code, result = status(instance, probe=arguments.command == "probe")
    else:
      result = (
        _readiness(_owned_state(instance)[0])
        if arguments.command == "ready"
        else _change(arguments.command, instance, arguments.yes)
      )
      exit_code = 0 if result.get("status") == "ok" else 1
  except (
    FileNotFoundError,
    OSError,
    RuntimeError,
    subprocess.SubprocessError,
    TimeoutError,
    ValueError,
  ) as error:
    print(f"ERROR: {error}", file=sys.stderr)
    return 1
  print(_stable_json(result), end="")
  return exit_code


if __name__ == "__main__":
  raise SystemExit(main())
