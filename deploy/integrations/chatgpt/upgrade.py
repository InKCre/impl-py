"""Upgrade a personal Heroku deployment to the current stable Core release."""

import argparse
from datetime import UTC, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

from scripts.startup_progress import DEFAULT_TOTAL_WAIT_SECONDS

ROOT = Path(__file__).resolve().parents[3]
INTEGRATION = Path(__file__).resolve().parent
CORE = "ghcr.io/inkcre/impl-py"
DIGEST = r"sha256:[0-9a-f]{64}"
REVISION_LABEL = "org.opencontainers.image.revision"
BASE_LABEL = "io.inkcre.chatgpt.core-image"
LAUNCHER = ["python", "/opt/inkcre-chatgpt/launcher.py"]
OWNER_URL = "MIGRATION_DATABASE_URL"
DEFAULT_TRANSFER_RETRY_SECONDS = 8 * 60
INITIAL_TRANSFER_RETRY_DELAY = 10
MAX_TRANSFER_RETRY_DELAY = 60
HTTP_STATUS_PREFIX = r"(?:^|:\s+|\b(?:status(?: code)?[:=]?|http(?:/\d(?:\.\d)?)?)\s+)"
TRANSFER_ERRORS = (
  (
    r"\b(?:unauthorized|authentication required|authorization failed|denied|forbidden)\b"
    r"|\b(?:status(?: code)?[:=]?\s+)(?:401|403)\b",
    "registry authentication or authorization failed",
    False,
  ),
  (
    r"dockerfile parse error|failed to (?:read|parse) dockerfile"
    r"|did not complete successfully",
    "Docker build instructions failed",
    False,
  ),
  (
    r"\bx509:|certificate verify failed",
    "registry TLS certificate validation failed",
    False,
  ),
  (
    HTTP_STATUS_PREFIX + r"4[0-9]{2}\b",
    "registry rejected the HTTP request",
    False,
  ),
  (
    r"connection reset|connection refused|network is unreachable|broken pipe|"
    r"(?:^|:\s+)(?:unexpected )?eof$",
    "network connection interrupted or unavailable",
    True,
  ),
  (
    r"i/o timeout|tls handshake timeout|context deadline exceeded|"
    r"client\.timeout exceeded|temporary failure in name resolution",
    "network request timed out or DNS was temporarily unavailable",
    True,
  ),
  (
    HTTP_STATUS_PREFIX + r"5[0-9]{2}\b",
    "registry or gateway temporarily unavailable",
    True,
  ),
  (
    r"\bfailed to do request\b",
    "registry HTTP request failed",
    True,
  ),
)
CONTRACT = {
  "database": "ok",
  "migration": "ok",
  "roles": "ok",
  "privileges": "ok",
  "catalog": "ok",
  "seed": "not_required",
}
RUNTIME_LOGIN = """
from app.database_contract.connection import database_connection
from app.database_contract.constants import CORE_RUNTIME_ROLE

with database_connection() as connection, connection.cursor() as cursor:
  cursor.execute("SET TRANSACTION READ ONLY")
  cursor.execute("SELECT current_user")
  print("ok" if cursor.fetchone()[0] == CORE_RUNTIME_ROLE else "wrong role")
"""
ACTIVE_JOBS = """
from app.database_contract.connection import database_connection
from app.database_contract.constants import PROTOCOL_SCHEMA
from psycopg import sql

with database_connection() as connection, connection.cursor() as cursor:
  cursor.execute("SET TRANSACTION READ ONLY")
  cursor.execute("SET LOCAL statement_timeout = '10s'")
  cursor.execute(sql.SQL(
    "SELECT EXISTS (SELECT 1 FROM {}.jobs WHERE status IN ('pending', 'running'))"
  ).format(sql.Identifier(PROTOCOL_SCHEMA)))
  print("active" if cursor.fetchone()[0] else "idle")
"""


class UpgradeError(Exception):
  pass


def require(condition, message):
  if not condition:
    raise UpgradeError(message)


def now():
  return datetime.now(UTC)


def database_identity(value, *, neon=False):
  url = urlsplit(value)
  require(
    url.scheme in {"postgres", "postgresql", "postgresql+psycopg"}
    and url.username
    and url.hostname
    and url.path.startswith("/")
    and len(url.path) > 1
    and not {"host", "hostaddr", "port", "dbname", "service", "user"}.intersection(
      key for key, _ in parse_qsl(url.query, keep_blank_values=True)
    ),
    "Expected a PostgreSQL URL with an explicit host and database.",
  )
  first, dot, remainder = url.hostname.partition(".")
  return (
    first.removesuffix("-pooler") + dot + remainder if neon else url.hostname,
    url.port or 5432,
    unquote(url.path[1:]),
  )


def contract_status(report):
  return {
    name: component["status"]
    for name, component in report.items()
    if isinstance(component, dict) and "status" in component
  }


def write_receipt(path, receipt):
  temporary = path.with_suffix(".tmp")
  temporary.write_text(json.dumps(receipt) + "\n")
  temporary.replace(path)


def transfer_error(result):
  # Use the final diagnostic, since progress output can contain unrelated failures.
  # Only fixed descriptions reach the terminal. Registry output can contain signed URLs.
  lines = (result.stderr.strip() or result.stdout.strip()).splitlines()
  diagnostic = next(
    (
      line
      for line in reversed(lines)
      if line.strip() and not line.startswith("View build details:")
    ),
    "",
  )
  for pattern, summary, retry in TRANSFER_ERRORS:
    if re.search(pattern, diagnostic, re.IGNORECASE):
      return summary, retry
  return "Docker command failed; see the private failure log", False


class Upgrade:
  def __init__(self, args):
    self.args = args
    self.owner_url = os.environ.get(OWNER_URL, "")
    excluded = {
      OWNER_URL,
      "DATABASE_URL",
      "PYTHONPATH",
      "PYTHONHOME",
      "PDM_PROJECT",
      "PDM_PYTHON",
    }
    self.env = {
      key: value
      for key, value in os.environ.items()
      if key not in excluded and not key.startswith("PG")
    }
    self.env.update(
      PDM_IGNORE_ACTIVE_VENV="1",
      PDM_CHECK_UPDATE="false",
      PDM_VENV_IN_PROJECT="true",
      INKCRE_ENV_FILE="",
    )
    self.registry = f"registry.heroku.com/{args.app}/web"
    self.target = args.neon_project or f"postgresql://{args.postgres_target}"
    self.neon = f"/projects/{args.neon_project}" if args.neon_project else None
    self.stage = "initialization"
    self.completed = "none"
    self.registry_status = "unchanged"
    self.release_status = "unchanged"
    self.catalog_status = "unchanged"
    self.recovery = None
    self.previous = None
    self.failure_log = None

  def start(self, stage):
    self.stage = stage
    print(f"Running {stage}", flush=True)

  def complete(self):
    self.completed = self.stage

  def run(
    self, *command, cwd=ROOT, database_url=None, allow_failure=False, timeout=90, step=None
  ):
    name = step or Path(command[0]).name
    env = self.env
    if database_url is not None:
      env = {
        **env,
        OWNER_URL: database_url,
        "PGCONNECT_TIMEOUT": "10",
      }
      host = urlsplit(database_url).hostname or ""
      # Neon's pooler rejects startup options; the process timeout still applies.
      if not host.partition(".")[0].endswith("-pooler"):
        env["PGOPTIONS"] = "-c statement_timeout=30000"
    try:
      result = subprocess.run(  # noqa: S603
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        check=False,
      )
    except subprocess.TimeoutExpired as exc:
      if step:
        diagnostics = b"\n".join(part for part in (exc.stdout, exc.stderr) if part)
        self.record_failure(name, "timed out", diagnostics.decode(errors="replace"))
        raise UpgradeError(f"{name} timed out after {timeout} seconds.") from None
      raise UpgradeError(f"{name} could not finish.") from None
    except OSError as exc:
      if step:
        self.record_failure(name, "could not start", str(exc))
        raise UpgradeError(f"{name} could not start.") from None
      raise UpgradeError(f"{name} could not finish.") from None
    if result.returncode != 0:
      diagnostics = result.stderr if step is None else result.stdout + "\n" + result.stderr
      self.record_failure(name, f"exited {result.returncode}", diagnostics)
      if not allow_failure:
        raise UpgradeError(f"{name} exited {result.returncode}.")
    return result

  def record_failure(self, name, status, diagnostics):
    # CLI diagnostics can include credentials, so keep them in an owner-only file.
    path = self.args.state_dir / f"{self.args.app}.log"
    with os.fdopen(
      os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w"
    ) as log:
      log.write(f"[{now().isoformat()}] {self.stage}: {name} {status}\n")
      log.write(diagnostics[-8000:].rstrip() + "\n")
    self.failure_log = path

  def run_transfer(self, step, *command, timeout):
    # Keep the command timeout independent: an in-flight retry may finish after the cutoff.
    deadline = time.monotonic() + self.args.transfer_retry_seconds
    delay = INITIAL_TRANSFER_RETRY_DELAY
    attempt = 1
    while True:
      result = self.run(*command, timeout=timeout, step=step, allow_failure=True)
      if result.returncode == 0:
        return result
      summary, retry = transfer_error(result)
      if not retry:
        raise UpgradeError(f"{step} exited {result.returncode}: {summary}.")
      if time.monotonic() + delay >= deadline:
        break
      print(
        f"{step} attempt {attempt} failed: {summary}. Retrying in {delay}s.",
        flush=True,
      )
      time.sleep(delay)
      if time.monotonic() >= deadline:
        break
      attempt += 1
      delay = min(delay * 2, MAX_TRANSFER_RETRY_DELAY)
    raise UpgradeError(
      f"{step} exited {result.returncode}: {summary}. Retry budget exhausted."
    )

  def output(self, *command, **kwargs):
    return self.run(*command, **kwargs).stdout.strip()

  def read_json(self, *command, **kwargs):
    return json.loads(self.output(*command, **kwargs))

  def heroku(self, *command, **kwargs):
    return self.output("heroku", *command, "--app", self.args.app, **kwargs)

  def digest(self, image, *, pulling=False):
    command = (
      "docker",
      "buildx",
      "imagetools",
      "inspect",
      "--format",
      "{{.Manifest.Digest}}",
      image,
    )
    result = (
      self.run_transfer("pull manifest", *command, timeout=90)
      if pulling
      else self.run(*command)
    )
    digest = result.stdout.strip()
    message = "Registry did not return a manifest digest."
    require(
      re.fullmatch(DIGEST, digest), f"pull manifest: {message}" if pulling else message
    )
    return digest

  def revision(self):
    version_ref = f"{CORE}:{self.args.version}"
    digest = self.digest(version_ref)
    base = f"{CORE}@{digest}"
    revision = self.output(
      "docker",
      "buildx",
      "imagetools",
      "inspect",
      "--format",
      '{{index .Image.Config.Labels "org.opencontainers.image.revision"}}',
      base,
    )
    require(
      re.fullmatch(r"[0-9a-f]{40}", revision), "Core image has no valid source revision."
    )
    require(
      self.digest(f"{CORE}:stable") == self.digest(f"{CORE}:{revision}") == digest,
      "Version, stable and source SHA must resolve to the same Core manifest.",
    )
    print(f"Core {self.args.version} {revision} {digest}", flush=True)
    return revision, base

  def source(self, revision, directory):
    found = self.run("git", "cat-file", "-e", f"{revision}^{{commit}}", allow_failure=True)
    if found.returncode != 0:
      self.run("git", "fetch", "--no-tags", "origin", revision, timeout=300)
    archive = directory / "source.tar"
    checkout = directory / "source"
    checkout.mkdir()
    self.run("git", "archive", "--output", str(archive), revision)
    self.run("tar", "-xf", str(archive), "-C", str(checkout))
    version = tomllib.loads((checkout / "pyproject.toml").read_text())["project"]["version"]
    require(
      version == self.args.version, "Candidate source version disagrees with the image tag."
    )
    return checkout

  def image(self, reference, revision, base):
    (image,) = self.read_json("docker", "image", "inspect", reference)
    config = image["Config"]
    require(
      image["Os"] == "linux"
      and image["Architecture"] == "amd64"
      and config["Cmd"] == LAUNCHER
      and config["Labels"].get(REVISION_LABEL) == revision
      and config["Labels"].get(BASE_LABEL) == base
      and re.fullmatch(DIGEST, image["Id"]),
      "Image is not the linux/amd64 ChatGPT composition for this Core revision and digest.",
    )
    return image["Id"]

  def transfer(self, checkout, revision, base):
    local_id = None
    if not self.args.skip_push:
      self.run_transfer(
        "build",
        "bash",
        str(INTEGRATION / "build.sh"),
        base,
        self.registry,
        str(checkout / INTEGRATION.relative_to(ROOT)),
        timeout=1800,
      )
      local_id = self.image(self.registry, revision, base)
      self.registry_status = "push attempted"
      # Uploaded layers are kept, so another push resumes after a network failure.
      self.run_transfer("push", "docker", "push", self.registry, timeout=1800)
    digest = self.digest(self.registry, pulling=True)
    # Resolve the remote descriptor before pulling to avoid inspecting the local tag.
    pinned = f"{self.registry}@{digest}"
    self.run_transfer(
      "pull", "docker", "pull", "--platform", "linux/amd64", pinned, timeout=900
    )
    remote_id = self.image(pinned, revision, base)
    if local_id is not None:
      require(
        remote_id == local_id, "Registry composition differs from the locally built image."
      )
      self.registry_status = f"pushed {digest}"
    print(f"Heroku composition {digest}", flush=True)
    return digest

  def database_parent(self, checkout):
    app_url = self.heroku("config:get", "DATABASE_URL")
    identity = database_identity(self.owner_url, neon=bool(self.neon))
    require(
      identity == database_identity(app_url, neon=bool(self.neon)),
      "The local owner URL and the Heroku runtime URL target different databases.",
    )
    if self.neon:
      endpoints = self.read_json("neonctl", "api", f"{self.neon}/endpoints")["endpoints"]
      parents = {item["branch_id"] for item in endpoints if item["host"] == identity[0]}
      require(
        len(parents) == 1,
        "The target database endpoint is not uniquely in this Neon project.",
      )
      parent = parents.pop()
    else:
      host, port, name = identity
      require(
        self.args.postgres_target == f"{host}:{port}/{name}",
        "Expected PostgreSQL target does not match the owner and runtime URLs.",
      )
      parent = None
    probe = self.run(
      "pdm",
      "run",
      "python",
      "-c",
      RUNTIME_LOGIN,
      cwd=checkout,
      database_url=app_url,
      allow_failure=True,
    )
    require(
      probe.returncode == 0 and probe.stdout.strip() == "ok",
      "Heroku runtime database login or current_user verification failed.",
    )
    return parent

  def readiness(self, checkout):
    result = self.run(
      "pdm",
      "run",
      "python",
      "scripts/container.py",
      "db",
      "ready",
      "--profile",
      "runtime",
      "--json",
      cwd=checkout,
      database_url=self.owner_url,
      allow_failure=True,
    )
    report = json.loads(result.stdout)
    require(
      report["format"] == 1 and report["profile"] == "runtime",
      "Unknown database readiness report.",
    )
    statuses = contract_status(report)
    if result.returncode == 0 and report["status"] == "ok" and statuses == CONTRACT:
      return True
    checks = ", ".join(
      name for name, expected in CONTRACT.items() if statuses.get(name) != expected
    )
    problems = report.get("catalog", {}).get("problems")
    require(
      result.returncode == 1
      and report["status"] == "error"
      and statuses == {**CONTRACT, "catalog": "error"}
      and isinstance(problems, list)
      and problems,
      f"Database readiness blocked delivery ({checks or 'unexpected result'}).",
    )
    return False

  def gate(self, checkout):
    require(
      self.output(
        "pdm", "run", "python", "-c", ACTIVE_JOBS, cwd=checkout, database_url=self.owner_url
      )
      == "idle",
      "Target database has pending or running Jobs.",
    )
    current = now()
    nearest = min(
      abs(
        (
          current
          - (
            current.replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(hours=hour)
          )
        ).total_seconds()
      )
      for hour in (0, 12, 24)
    )
    require(
      nearest > self.args.block_minutes * 60,
      "Inside the protected window around 00:00 or 12:00 UTC.",
    )

  def backup(self, parent):
    name = f"core-upgrade-{now():%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    expires = (now() + timedelta(days=7)).isoformat(timespec="seconds")
    self.recovery = f"{name} (creation not confirmed)"
    result = self.read_json(
      "neonctl",
      "api",
      f"{self.neon}/branches",
      "--method",
      "POST",
      "--data",
      json.dumps({"branch": {"name": name, "parent_id": parent, "expires_at": expires}}),
    )
    branch_id = result["branch"]["id"]
    require(re.fullmatch(r"br-[a-z0-9-]+", branch_id), "Invalid recovery branch ID.")
    self.recovery = f"{name} ({branch_id}, expires {expires})"
    deadline = time.monotonic() + 45
    for operation in result["operations"]:
      while operation["status"] != "finished":
        require(
          operation["status"] in {"scheduling", "running"} and time.monotonic() < deadline,
          "Neon did not complete the recovery branch operation.",
        )
        operation_id = operation["id"]
        require(re.fullmatch(r"[a-z0-9-]+", operation_id), "Invalid Neon operation ID.")
        time.sleep(2)
        operation = self.read_json(
          "neonctl", "api", f"{self.neon}/operations/{operation_id}", timeout=15
        )["operation"]
    path = f"{self.neon}/branches/{branch_id}"
    saved = self.read_json("neonctl", "api", path)["branch"]
    endpoints = self.read_json("neonctl", "api", f"{path}/endpoints")["endpoints"]
    require(
      saved["name"] == name
      and saved["parent_id"] == parent
      and datetime.fromisoformat(saved["expires_at"]) == datetime.fromisoformat(expires)
      and endpoints == [],
      "Neon did not confirm the compute-free recovery branch and seven-day expiration.",
    )

  def release_state(self):
    deadline = time.monotonic() + 180
    while True:
      releases = sorted(
        json.loads(self.heroku("releases", "--json", "--num", "100")),
        key=lambda release: release["version"],
        reverse=True,
      )
      require(releases, "Heroku returned no release records.")
      latest = releases[0]
      if latest["status"] != "pending":
        break
      require(time.monotonic() < deadline, "Heroku release is still pending.")
      time.sleep(3)
    current = [row for row in releases if row["current"]]
    require(
      len(current) == 1
      and current[0]["status"] == "succeeded"
      and latest["status"] in {"succeeded", "failed", "expired"},
      "Could not identify the active successful Heroku release.",
    )
    return latest["version"], latest["status"], current[0]["version"]

  def verify(self, version):
    self.run(
      sys.executable,
      "-m",
      "deploy.integrations.chatgpt.heroku",
      "verify",
      "--app",
      self.args.app,
      "--total-wait-seconds",
      str(self.args.total_wait_seconds),
      "--release",
      str(version),
      timeout=self.args.total_wait_seconds + 90,
    )
    require(
      self.release_state()[2] == version, "Heroku release changed during verification."
    )
    print(
      f"ChatGPT and enabled Extensions verified on {self.args.app}, release v{version}.",
      flush=True,
    )

  def deploy(self, receipt_path):
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    if receipt:
      self.start("previous release state")
      self.recovery = receipt["recovery"]
      self.previous = receipt["before"]
      self.catalog_status = receipt["catalog"]
      self.release_status = "unknown"
      latest, status, active = self.release_state()
      target = receipt["after"]
      if target is None:
        expected = receipt.get("expected", receipt["before"] + 1)
        require(
          expected == latest,
          "An earlier release attempt has an unknown outcome. Resolve it before retrying.",
        )
        if status == "succeeded":
          target = latest
          write_receipt(receipt_path, {**receipt, "after": target})
        else:
          receipt_path.unlink()
      if target == active:
        self.release_status = f"released v{target}"
        version = receipt.get("version")
        if version is None:
          source = self.output("git", "show", f"{receipt['revision']}:pyproject.toml")
          version = tomllib.loads(source)["project"]["version"]
        if version == self.args.version and receipt["project"] == self.target:
          self.start("ChatGPT verification")
          self.verify(active)
          self.complete()
          return
      self.recovery = self.previous = None
      self.release_status = self.catalog_status = "unchanged"

    self.start("Core image identity")
    revision, base = self.revision()
    self.complete()
    require(self.owner_url, f"Set {OWNER_URL} in the local process environment.")
    with tempfile.TemporaryDirectory(prefix="inkcre-chatgpt-") as scratch:
      self.start("candidate source and ChatGPT image transfer")
      checkout = self.source(revision, Path(scratch))
      registry_digest = self.transfer(checkout, revision, base)
      self.complete()

      self.start("local database contract")
      self.run(
        sys.executable,
        "-m",
        "deploy.integrations.chatgpt.heroku",
        "preflight",
        "--app",
        self.args.app,
      )
      self.run(
        "pdm",
        "install",
        "-G",
        "app",
        "--prod",
        "--frozen-lockfile",
        cwd=checkout,
        timeout=900,
      )
      parent = self.database_parent(checkout)
      if not self.readiness(checkout):
        require(
          self.args.reconcile_builtins,
          "Built-in catalog differs. Opt in with --reconcile-builtins.",
        )
        self.gate(checkout)
        self.catalog_status = "reconciliation attempted"
        self.run(
          "pdm",
          "run",
          "python",
          "scripts/container.py",
          "db",
          "reconcile-builtins",
          cwd=checkout,
          database_url=self.owner_url,
        )
        self.catalog_status = "reconciled"
        require(self.readiness(checkout), "Catalog still differs after reconciliation.")
      self.complete()

      self.start("release gate")
      state = self.release_state()
      latest, _, previous = state
      require(self.digest(self.registry) == registry_digest, "Heroku registry tag changed.")
      require(
        self.database_parent(checkout) == parent,
        "The target database changed during preflight.",
      )
      self.gate(checkout)
      self.complete()

      if self.neon:
        self.start("Neon recovery branch")
        self.backup(parent)
        self.complete()

      self.start("Heroku release")
      # Preflight can run into the protected window.
      require(self.release_state() == state, "Heroku release changed before switching.")
      require(self.digest(self.registry) == registry_digest, "Heroku registry tag changed.")
      self.gate(checkout)
      self.previous = previous
      receipt = {
        "revision": revision,
        "version": self.args.version,
        "project": self.target,
        "expected": latest + 1,
        "before": previous,
        "after": None,
        "recovery": self.recovery,
        "catalog": self.catalog_status,
      }
      write_receipt(receipt_path, receipt)
      self.release_status = "unknown"
      self.run(
        "heroku",
        "container:release",
        "web",
        "--app",
        self.args.app,
        timeout=300,
        allow_failure=True,
      )
      newest, status, current = self.release_state()
      require(
        newest == receipt["expected"], "Could not confirm a single new Heroku release."
      )
      if status != "succeeded":
        receipt_path.unlink()
        self.release_status = f"unchanged (v{current}); release v{newest} {status}"
        raise UpgradeError(f"Heroku release {status}.")
      require(current == newest, "The new Heroku release is not active.")
      self.release_status = f"released v{current}"
      write_receipt(receipt_path, {**receipt, "after": current})
      self.complete()

      self.start("ChatGPT verification")
      self.verify(current)
      self.complete()

  def report(self):
    print(
      f"Last completed: {self.completed}. Heroku: {self.release_status}. "
      f"Registry: {self.registry_status}. Database catalog: {self.catalog_status}.",
      flush=True,
    )
    if self.recovery:
      print(f"Neon recovery: {self.recovery}", flush=True)
    if self.previous is not None:
      print(
        "Heroku rollback: "
        + shlex.join(
          [
            "heroku",
            "releases:rollback",
            f"v{self.previous}",
            "--app",
            self.args.app,
          ]
        ),
        flush=True,
      )


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("version", help="Stable Core version, e.g. 0.30.0")
  parser.add_argument("--app", required=True, help="Heroku app name")
  target = parser.add_mutually_exclusive_group(required=True)
  target.add_argument("--neon-project", help="Neon project ID")
  target.add_argument(
    "--postgres-target",
    help="Direct PostgreSQL host:port/database, without a recovery branch",
  )
  parser.add_argument(
    "--plan",
    "--dry-run",
    action="store_true",
    help="Print the plan without running commands",
  )
  parser.add_argument(
    "--skip-push",
    action="store_true",
    help="Reuse a verified composition in the Heroku registry",
  )
  parser.add_argument(
    "--transfer-retry-seconds",
    type=int,
    default=DEFAULT_TRANSFER_RETRY_SECONDS,
    help="Retry seconds per transfer step (default %(default)s, 0 disables retries)",
  )
  parser.add_argument(
    "--reconcile-builtins",
    action="store_true",
    help="Allow repairing isolated built-in catalog drift",
  )
  parser.add_argument(
    "--block-minutes",
    type=int,
    default=30,
    help="Minutes on each side of 00:00 and 12:00 UTC",
  )
  parser.add_argument(
    "--total-wait-seconds",
    type=int,
    default=DEFAULT_TOTAL_WAIT_SECONDS,
    help="Maximum total wait for startup verification",
  )
  default_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
  parser.add_argument(
    "--state-dir", type=Path, default=default_state / "inkcre/chatgpt-upgrade"
  )
  args = parser.parse_args(argv)
  if args.total_wait_seconds <= 0:
    parser.error("--total-wait-seconds must be positive")
  if args.transfer_retry_seconds < 0:
    parser.error("--transfer-retry-seconds must be non-negative")
  if not (
    re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.version)
    and re.fullmatch(r"[a-z][a-z0-9-]*", args.app)
    and (
      re.fullmatch(r"[a-z0-9-]+", args.neon_project)
      if args.neon_project
      else re.fullmatch(
        r"[a-zA-Z0-9_.-]+:[0-9]+/[a-zA-Z0-9_.-]+", args.postgres_target or ""
      )
    )
    and 1 <= args.block_minutes < 360
  ):
    parser.error(
      "Supply a version X.Y.Z, valid app and project IDs, and a window of 1–359 minutes."
    )

  if args.plan:
    destination = (
      f"Neon project {args.neon_project}"
      if args.neon_project
      else f"PostgreSQL {args.postgres_target}"
    )
    recovery = (
      "Create and read back a compute-free Neon branch expiring in seven days."
      if args.neon_project
      else "Direct PostgreSQL, no automatic recovery branch."
    )
    transfer = (
      "verify pushed composition"
      if args.skip_push
      else "build, push and verify composition"
    )
    catalog = (
      "catalog-only reconciliation allowed"
      if args.reconcile_builtins
      else "read-only contract"
    )
    print(
      f"Plan for {args.app}, Core {args.version}, {destination}:\n"
      f"1. Match version/stable/source SHA manifests and OCI revision.\n"
      f"2. {transfer}.\n"
      f"3. Preflight the matching local source and database ({catalog}).\n"
      f"4. Require no active Jobs and avoid 00:00/12:00 UTC by {args.block_minutes} min.\n"
      f"5. {recovery}\n"
      "6. Release web, verify ChatGPT and print recovery information."
    )
    return 0

  upgrade = Upgrade(args)
  try:
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.state_dir / f"{args.app}.lock").open("a") as lock:
      try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        raise UpgradeError("Another local upgrade holds the app lock.") from None
      upgrade.deploy(args.state_dir / f"{args.app}.json")
  except UpgradeError as exc:
    print(f"Stopped at {upgrade.stage}: {exc}", file=sys.stderr)
    if upgrade.failure_log is not None:
      print(
        f"Command errors (may contain credentials): {upgrade.failure_log}", file=sys.stderr
      )
    return 1
  except (KeyError, OSError, ValueError, TypeError, AttributeError, KeyboardInterrupt):
    print(f"Stopped at {upgrade.stage}: no valid result or interrupted.", file=sys.stderr)
    return 1
  finally:
    upgrade.report()
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
