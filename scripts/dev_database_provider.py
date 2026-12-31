from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
import json
import os
import re
import shlex
import socket
import subprocess
from typing import Literal


PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = PROJECT_ROOT / "docker-compose.yml"
BASE_CONFIG = PROJECT_ROOT / "svc.json"
LOCAL_ENV_FILE = PROJECT_ROOT / ".svc.env.local"
LOCAL_CONFIG = PROJECT_ROOT / "svc.local.json"
RUNTIME_ROOT = PROJECT_ROOT / ".runtime"
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

BUILD_CONTEXT_PATHS = (
  Path("Dockerfile"),
  Path(".dockerignore"),
  Path("README.md"),
  Path("LICENSE"),
  Path("alembic.ini"),
  Path("app"),
  Path("inkcre_core"),
  Path("libs"),
  Path("migrations"),
  Path("pdm.lock"),
  Path("pyproject.toml"),
  Path("run.py"),
  Path("scripts"),
  Path("utils"),
)


@dataclass(frozen=True)
class DatabaseProvider:
  """Validated Docker provider selected by committed plus machine-local SVC config."""

  kind: str
  target: str | None = None
  docker_bin: str | None = None
  forward_host: str | None = None

  def as_dict(self) -> dict[str, str | None]:
    """Return a stable JSON representation."""
    return asdict(self)


@dataclass(frozen=True)
class ProviderDiagnostics:
  """Stable identity of the selected Docker daemon."""

  kind: str
  engine: str
  compose: str
  daemon_id: str
  daemon_name: str
  target: str | None = None

  def as_dict(self) -> dict[str, str | None]:
    """Return a stable JSON representation."""
    return asdict(self)


def _optional_json(path: Path) -> dict:
  if not path.is_file():
    return {}
  value = json.loads(path.read_text())
  if not isinstance(value, dict):
    raise ValueError(f"{path.name} must contain a JSON object")
  return value


def _main_worktree_root(worktree_root: Path) -> Path | None:
  try:
    raw = subprocess.check_output(
      ("git", "rev-parse", "--git-common-dir"),
      cwd=worktree_root,
      stderr=subprocess.DEVNULL,
      text=True,
      timeout=5,
    ).strip()
  except (OSError, subprocess.SubprocessError):
    return None
  common_dir = (worktree_root / raw).resolve()
  if common_dir.name == ".git" and common_dir.parent != worktree_root.resolve():
    return common_dir.parent
  return None


def _optional_env_file(path: Path) -> dict[str, str]:
  if path.is_symlink() or (path.exists() and not path.is_file()):
    raise ValueError(f"{path.name} must be a regular, non-symlink file")
  if not path.is_file():
    return {}
  # SVC uses parse_stream without shell expansion. Keep diagnostics free of input.
  try:
    from dotenv.parser import parse_stream
  except ModuleNotFoundError as error:
    raise RuntimeError("Read .svc.env.local through pdm run dev:database") from error

  values: dict[str, str] = {}
  with path.open(encoding="utf-8") as stream:
    for item in parse_stream(stream):
      if item.key is None and not item.error:
        continue
      if (
        not item.key
        or not ENV_NAME_PATTERN.fullmatch(item.key)
        or item.value is None
        or "\0" in item.value
      ):
        raise ValueError(f"{path}:{item.original.line}: expected NAME=value")
      values[item.key] = item.value
  return values


def _provider_environment(config: dict, path: Path) -> dict[str, str]:
  if config.get("schema_version") == 6 or "services" in config:
    fields = ("services", "database", "external", "start")
    label = "database service start command"
  else:
    fields = ("dev", "resources", "database", "actions", "ensure")
    label = "database ensure action"
  try:
    for field in fields:
      config = config[field]
    environment = config.get("env", {})
  except KeyError:
    return {}
  except (AttributeError, TypeError) as error:
    raise ValueError(f"{path.name} has an invalid {label}") from error
  if not isinstance(environment, dict) or not all(
    isinstance(name, str) and isinstance(value, str) for name, value in environment.items()
  ):
    raise ValueError(f"{path.name}: database start env must contain string values")
  return environment


def _validate_ssh_alias(value: str, label: str) -> str:
  if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
    raise ValueError(f"{label} must be one SSH-config host alias")
  return value


def quote_environment_value(value: str) -> str:
  """Quote one value for the instance's Compose env file."""
  if not value or any(char in value for char in "\0\n\r"):
    raise ValueError("Compose values must be nonempty and newline-free")
  return "'" + value.replace("'", "'\\''") + "'"


def resolve_database_provider() -> tuple[DatabaseProvider, dict[str, str]]:
  """Resolve the database provider and report where its selected settings came from."""
  base = _optional_json(BASE_CONFIG)
  # SVC already resolves both worktrees for service commands and readiness probes.
  # In particular the probe runs in system Python and needs no installed packages.
  layers: list[tuple[str, Mapping[str, str]]] = [("process environment", os.environ)]
  if not (
    os.getenv("SVC_SERVICE_NAME") == "database"
    and os.getenv("SVC_WORKSPACE") == str(PROJECT_ROOT)
  ):
    name = LOCAL_ENV_FILE.name
    layers.append((name, _optional_env_file(LOCAL_ENV_FILE)))
    if main := _main_worktree_root(LOCAL_ENV_FILE.parent):
      layers.append((f"main worktree {name}", _optional_env_file(main / name)))
  local = _optional_json(LOCAL_CONFIG)
  if local and local.get("schema_version", 5) != 5:
    raise ValueError(
      f"{LOCAL_CONFIG.name} must use SVC schema 5 or migrate to {LOCAL_ENV_FILE.name}"
    )
  layers.append((LOCAL_CONFIG.name, _provider_environment(local, LOCAL_CONFIG)))
  layers.append((BASE_CONFIG.name, _provider_environment(base, BASE_CONFIG)))
  sources: dict[str, str] = {}

  def configured_value(name: str, default: str = "") -> str:
    for source, environment in layers:
      value = environment.get(name)
      if value is not None:
        sources[name] = source
        return value
    sources[name] = "default"
    return default

  kind_key = "INKCRE_DATABASE_PROVIDER"
  kind = configured_value(kind_key, "local")
  if kind == "local":
    return DatabaseProvider(kind="local"), sources
  if kind != "ssh":
    raise ValueError(f"{kind_key} from {sources[kind_key]} must be local or ssh")

  target = configured_value("INKCRE_DATABASE_SSH_TARGET")
  if not target:
    raise ValueError("SSH database provider requires INKCRE_DATABASE_SSH_TARGET")
  docker_bin = configured_value("INKCRE_DATABASE_SSH_DOCKER_BIN", "docker")
  if docker_bin != "docker":
    raise ValueError(
      "SSH requires docker on the remote PATH. Remove INKCRE_DATABASE_SSH_DOCKER_BIN "
      "after checking that docker selects the original daemon."
    )
  forward_host = configured_value("INKCRE_DATABASE_SSH_FORWARD_HOST", "127.0.0.1")
  provider = DatabaseProvider(
    kind=kind,
    target=_validate_ssh_alias(target, "SSH database provider target"),
    docker_bin=docker_bin,
    forward_host=_validate_ssh_alias(forward_host, "remote forwarding host"),
  )
  return provider, sources


def available_port() -> int:
  """Reserve and release one collision-safe local loopback port."""
  with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    return int(listener.getsockname()[1])


def _run(
  arguments: Sequence[str],
  *,
  cwd: Path = PROJECT_ROOT,
  env: Mapping[str, str] | None = None,
  timeout: int = 180,
) -> subprocess.CompletedProcess:
  return subprocess.run(  # noqa: S603
    list(arguments),
    cwd=cwd,
    stdin=subprocess.DEVNULL,
    env=env,
    check=True,
    capture_output=True,
    timeout=timeout,
  )


def _compose_failure(
  error: subprocess.CalledProcessError,
  compose_environment: Path | None,
  provider: DatabaseProvider,
) -> RuntimeError:
  raw_diagnostics = b"\n".join(value for value in (error.stderr, error.stdout) if value)
  diagnostics = raw_diagnostics.decode(errors="replace")
  try:
    for line in compose_environment.read_text().splitlines() if compose_environment else ():
      tokens = shlex.split(line, comments=False, posix=True)
      if len(tokens) != 1 or "=" not in tokens[0]:
        continue
      name, value = tokens[0].split("=", 1)
      if value and any(marker in name for marker in ("PASSWORD", "SECRET", "TOKEN")):
        diagnostics = diagnostics.replace(value, "[REDACTED]")
  except (OSError, ValueError):
    diagnostics = "provider diagnostics could not be decoded safely"

  diagnostics = "".join(
    character for character in diagnostics if character in "\n\r\t" or ord(character) >= 32
  ).strip()
  if len(diagnostics) > 4096:
    diagnostics = f"…{diagnostics[-4095:]}"
  if not diagnostics:
    diagnostics = "the provider returned no diagnostics"
  return RuntimeError(
    f"{provider.kind} Docker Compose failed with exit {error.returncode}: {diagnostics}"
  )


def _included(name: str) -> bool:
  return (
    not name.startswith(".")
    and name not in {"__pycache__", "AGENTS.local.md"}
    and not name.endswith((".pyc", ".pyo", ".pyd", ".egg-info"))
  )


def iter_build_context_files() -> Iterable[Path]:
  """Yield the exact source surface admitted to the OCI development build."""
  for relative_path in BUILD_CONTEXT_PATHS:
    path = PROJECT_ROOT / relative_path
    if path.is_symlink() or not path.exists():
      raise FileNotFoundError(f"required Docker build input is missing: {relative_path}")
    if path.is_file():
      yield path
      continue
    for directory, folders, names in path.walk():
      folders[:] = filter(_included, folders)
      for name in names:
        file = directory / name
        if _included(name) and file.is_file() and not file.is_symlink():
          yield file


def _docker(
  provider: DatabaseProvider,
  *args: str,
  timeout: int,
  env_file: Path | None = None,
) -> str:
  if provider.kind == "ssh":
    # Do not interpolate local service credentials (e.g. OTEL headers) on a remote host.
    names = (
      "PATH",
      "HOME",
      "USER",
      "TMPDIR",
      "SSH_AUTH_SOCK",
      "DOCKER_CONFIG",
      "XDG_CONFIG_HOME",
      "XDG_RUNTIME_DIR",
      "SYSTEMROOT",
      "USERPROFILE",
    )
    env = {name: os.environ[name] for name in names if name in os.environ}
    env["DOCKER_HOST"] = f"ssh://{provider.target}"
  else:
    env = os.environ.copy()
    if env_file:
      # Compose gives shell variables priority over --env-file.
      for line in env_file.read_text().splitlines():
        env.pop(line.partition("=")[0], None)
  try:
    return _run(("docker", *args), env=env, timeout=timeout).stdout.decode()
  except subprocess.CalledProcessError as error:
    raise _compose_failure(error, env_file, provider) from error


def write_runtime_file(path: Path, text: str) -> None:
  """Single writer per instance. Probes must never read a partial descriptor."""
  pending = path.with_name(f".{path.name}.tmp")
  pending.touch(mode=0o600)
  pending.write_text(text, encoding="utf-8")
  pending.replace(path)


@dataclass(frozen=True)
class ComposeProject:
  provider: DatabaseProvider
  name: str
  env_file: Path

  def configure(self, values: dict[str, str]) -> None:
    env = {"INKCRE_COMPOSE_PROJECT_NAME": self.name, **values}
    data = "".join(
      f"{name}={quote_environment_value(value)}\n" for name, value in env.items()
    )
    write_runtime_file(self.env_file, data)

  def port(self, service: str, target: int) -> int:
    output = self.run("port", service, str(target), timeout=20).strip()
    match = re.search(r":([0-9]+)$", output)
    if match is None:
      raise RuntimeError(f"could not resolve published port for {service}:{target}")
    return int(match.group(1))

  def run(self, *arguments: str, timeout: int = 180) -> str:
    return _docker(
      self.provider,
      "compose",
      "--file",
      str(COMPOSE_FILE),
      "--env-file",
      str(self.env_file),
      "--project-name",
      self.name,
      *arguments,
      timeout=timeout,
      env_file=self.env_file,
    )


def diagnose_database_provider(provider: DatabaseProvider) -> ProviderDiagnostics:
  """Resolve the exact Docker daemon and Compose implementation."""
  identity = _docker(
    provider, "info", "--format", "{{.ID}}\n{{.Name}}\n{{.ServerVersion}}", timeout=15
  )
  compose = _docker(provider, "compose", "version", "--short", timeout=15)
  daemon_id, daemon_name, engine = identity.strip().splitlines()
  if not all((daemon_id, daemon_name, engine, compose.strip())):
    raise RuntimeError("Docker provider returned incomplete diagnostics")
  return ProviderDiagnostics(
    kind=provider.kind,
    target=provider.target,
    daemon_id=daemon_id,
    daemon_name=daemon_name,
    engine=engine,
    compose=compose.strip(),
  )


def control_socket(identity: str) -> Path:
  """Return the instance-owned OpenSSH control socket path."""
  path = RUNTIME_ROOT / "ssh" / identity
  if path.is_symlink() or (path.exists() and not path.is_socket()):
    raise ValueError(f"SSH control path is occupied by a non-socket file: {path}")
  return path


def _tunnel_command(
  provider: DatabaseProvider, path: str | None, action: Literal["check", "exit"]
) -> bool:
  if provider.kind == "local":
    return True
  if path is None:
    return False
  if provider.kind != "ssh" or not provider.target:
    raise ValueError("SSH database provider is incomplete")
  socket_path = control_socket(Path(path).name)
  if socket_path != Path(path):
    raise ValueError("SSH tunnel belongs to a different worktree")
  try:
    _run(
      ("ssh", "-S", socket_path.name, "-O", action, provider.target),
      cwd=socket_path.parent,
      timeout=5,
    )
  except subprocess.CalledProcessError:
    return False
  except (OSError, subprocess.SubprocessError) as error:
    raise RuntimeError(f"Could not {action} the development SSH tunnel") from error
  return True


def database_access_ready(
  provider: DatabaseProvider, control_socket_path: str | None
) -> bool:
  return _tunnel_command(provider, control_socket_path, "check")


def open_database_access(
  provider: DatabaseProvider,
  identity: str,
  local_ports: dict[str, int],
  remote_ports: dict[str, int],
  current_socket: str | None,
) -> str | None:
  """Open one instance-owned tunnel and return its control socket."""
  if provider.kind == "local":
    return None
  if provider.target is None or provider.forward_host is None:
    raise ValueError("SSH database provider is incomplete")
  socket_path = control_socket(identity)
  if current_socket == str(socket_path) and database_access_ready(provider, current_socket):
    return current_socket
  socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
  if socket_path.exists():
    close_database_access(provider, str(socket_path))
  forwards: list[str] = []
  for name in sorted(local_ports):
    forwards.extend(
      (
        "-L",
        f"{local_ports[name]}:{provider.forward_host}:{remote_ports[name]}",
      )
    )
  _run(
    (
      "ssh",
      "-M",
      "-S",
      socket_path.name,
      "-fnNT",
      "-o",
      "BatchMode=yes",
      "-o",
      "ExitOnForwardFailure=yes",
      *forwards,
      provider.target,
    ),
    cwd=socket_path.parent,
    timeout=15,
  )
  return str(socket_path)


def close_database_access(
  provider: DatabaseProvider,
  control_socket_path: str | None,
) -> None:
  """Close only the forwarding process named by the runtime descriptor."""
  if provider.kind == "local" or control_socket_path is None:
    return
  if not _tunnel_command(provider, control_socket_path, "exit") and database_access_ready(
    provider, control_socket_path
  ):
    raise RuntimeError("Previous SSH tunnel is still active. Retry when it can be closed.")
  control_socket(Path(control_socket_path).name).unlink(missing_ok=True)
