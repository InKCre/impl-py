"""Upgrade a personal Heroku deployment to the current stable Python App release."""

import argparse
from contextlib import contextmanager
import selectors
from datetime import UTC, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import tomllib

from scripts.startup_progress import DEFAULT_TOTAL_WAIT_SECONDS

from .checks import (
  ACTIVE_JOBS,
  CONTRACT,
  RUNTIME_LOGIN,
  UpgradeError,
  contract_status,
  require,
)
from .database import NeonProject, PostgresTarget
from .heroku_release import HerokuApp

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


def now():
  return datetime.now(UTC)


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
    self.host = HerokuApp(args.app, self.run)
    self.database = (
      NeonProject(args.neon_project, self.read_json)
      if args.neon_project
      else PostgresTarget(args.postgres_target)
    )
    self.stage = "initialization"
    self.completed = "none"
    self.transfer_status = "unchanged"
    self.release_status = "unchanged"
    self.catalog_status = "unchanged"
    self.previous = None
    self.failure_log = None

  def start(self, stage):
    self.stage = stage
    print(f"Running {stage}", flush=True)

  def complete(self):
    self.completed = self.stage

  def command_environment(self, database_url):
    env = self.env
    if database_url is not None:
      env = {
        **env,
        OWNER_URL: database_url,
        "PGCONNECT_TIMEOUT": "10",
      }
      if self.database.supports_options(database_url):
        env["PGOPTIONS"] = "-c statement_timeout=30000"
    return env

  def run(
    self, *command, cwd=ROOT, database_url=None, allow_failure=False, timeout=90, step=None
  ):
    name = step or Path(command[0]).name
    env = self.command_environment(database_url)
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
      re.fullmatch(r"[0-9a-f]{40}", revision),
      "Python App image has no valid source revision.",
    )
    require(
      self.digest(f"{CORE}:stable") == self.digest(f"{CORE}:{revision}") == digest,
      "Version, stable and source SHA must resolve to the same Python App manifest.",
    )
    print(f"Python App {self.args.version} {revision} {digest}", flush=True)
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
      "Expected the linux/amd64 ChatGPT image for this Python App revision and digest.",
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
        self.host.registry,
        str(checkout / INTEGRATION.relative_to(ROOT)),
        timeout=1800,
      )
      local_id = self.image(self.host.registry, revision, base)
      self.transfer_status = "push attempted"
      # Uploaded layers are kept, so another push resumes after a network failure.
      self.run_transfer("push", "docker", "push", self.host.registry, timeout=1800)
    digest = self.digest(self.host.registry, pulling=True)
    # Resolve the remote descriptor before pulling to avoid inspecting the local tag.
    pinned = f"{self.host.registry}@{digest}"
    self.run_transfer(
      "pull", "docker", "pull", "--platform", "linux/amd64", pinned, timeout=900
    )
    remote_id = self.image(pinned, revision, base)
    if local_id is not None:
      require(
        remote_id == local_id, "Registry composition differs from the locally built image."
      )
      self.transfer_status = f"pushed {digest}"
    print(f"{self.host.name} composition {digest}", flush=True)
    return digest

  def check_database_target(self, checkout):
    app_url = self.host.database_url()
    identity = self.database.resolve(self.owner_url, app_url)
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
      "Application runtime database login or current_user verification failed.",
    )
    return identity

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
    self.check_window()

  @contextmanager
  def hold_admission(self, checkout):
    """Keep the candidate's database transaction open until verification or parent exit."""
    with subprocess.Popen(  # noqa: S603
      ["pdm", "run", "python", "-c", ACTIVE_JOBS, "--hold-admission"],
      cwd=checkout,
      env=self.command_environment(self.owner_url),
      text=True,
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      stderr=subprocess.DEVNULL,
    ) as probe:
      assert probe.stdout and probe.stdin
      try:
        with selectors.DefaultSelector() as signals:
          signals.register(probe.stdout, selectors.EVENT_READ)
          require(
            signals.select(45) and probe.stdout.readline().strip() == "idle",
            "Cannot reserve Job admission or target has pending or running Jobs.",
          )
        self.check_window()
        yield
        require(probe.poll() is None, "Job admission guard exited during release.")
      finally:
        probe.stdin.close()
        try:
          probe.wait(timeout=10)
        except subprocess.TimeoutExpired:
          probe.kill()

  def check_window(self):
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

  def deploy(self, receipt_path):
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    if receipt:
      self.start("previous release state")
      self.database.recovery = receipt["recovery"]
      self.previous = receipt["before"]
      self.catalog_status = receipt["catalog"]
      self.release_status = "unknown"
      latest, status, active = self.host.release_state()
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
        if version == self.args.version and receipt["project"] == self.database.key:
          self.start("ChatGPT verification")
          self.host.verify(active, self.args.total_wait_seconds)
          self.complete()
          return
      self.database.recovery = self.previous = None
      self.release_status = self.catalog_status = "unchanged"

    self.start("Python App image identity")
    revision, base = self.revision()
    self.complete()
    require(self.owner_url, f"Set {OWNER_URL} in the local process environment.")
    with tempfile.TemporaryDirectory(prefix="inkcre-chatgpt-") as scratch:
      self.start("candidate source and ChatGPT image transfer")
      checkout = self.source(revision, Path(scratch))
      registry_digest = self.transfer(checkout, revision, base)
      self.complete()

      self.start("local database contract")
      self.host.preflight()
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
      identity = self.check_database_target(checkout)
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
      state = self.host.release_state()
      latest, _, previous = state
      require(
        self.digest(self.host.registry) == registry_digest,
        "Application registry tag changed.",
      )
      require(
        self.check_database_target(checkout) == identity,
        "The target database changed during preflight.",
      )
      self.gate(checkout)
      self.complete()

      if self.database.backup is not None:
        self.start("database recovery point")
        self.database.backup(identity, now())
        self.complete()

      self.start(f"{self.host.name} release")
      # Preflight can run into the protected window.
      require(
        self.host.release_state() == state, "Application release changed before switching."
      )
      require(
        self.digest(self.host.registry) == registry_digest,
        "Application registry tag changed.",
      )
      with self.hold_admission(checkout):
        self.previous = previous
        receipt = {
          "revision": revision,
          "version": self.args.version,
          "project": self.database.key,
          "expected": latest + 1,
          "before": previous,
          "after": None,
          "recovery": self.database.recovery,
          "catalog": self.catalog_status,
        }
        write_receipt(receipt_path, receipt)
        self.release_status = "unknown"
        self.host.release()
        newest, status, current = self.host.release_state()
        require(
          newest == receipt["expected"],
          "Could not confirm a single new application release.",
        )
        if status != "succeeded":
          receipt_path.unlink()
          self.release_status = f"unchanged (v{current}); release v{newest} {status}"
          raise UpgradeError(f"{self.host.name} release {status}.")
        require(current == newest, "The new application release is not active.")
        self.release_status = f"released v{current}"
        write_receipt(receipt_path, {**receipt, "after": current})
        self.complete()

        self.start("ChatGPT verification")
        self.host.verify(current, self.args.total_wait_seconds)
        self.complete()

  def report(self):
    print(
      f"Last completed: {self.completed}. {self.host.name}: {self.release_status}. "
      f"Registry: {self.transfer_status}. Database catalog: {self.catalog_status}.",
      flush=True,
    )
    if self.database.recovery:
      print(f"Database recovery: {self.database.recovery}", flush=True)
    if self.previous is not None:
      print(
        f"{self.host.name} rollback: {self.host.rollback_command(self.previous)}",
        flush=True,
      )


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("version", help="Stable Python App version, e.g. 0.30.0")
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
    help="Reuse a verified composition in the Application registry",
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

  upgrade = Upgrade(args)
  if args.plan:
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
      f"Plan for {args.app}, Python App {args.version}, {upgrade.database.description}:\n"
      f"1. Match version/stable/source SHA manifests and OCI revision.\n"
      f"2. {transfer}.\n"
      f"3. Preflight the matching local source and database ({catalog}).\n"
      f"4. Require no active Jobs and avoid 00:00/12:00 UTC by {args.block_minutes} min.\n"
      f"5. {upgrade.database.recovery_plan}\n"
      "6. Release web, verify ChatGPT and print recovery information."
    )
    return 0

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
