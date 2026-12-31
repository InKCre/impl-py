from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import TypedDict

import pytest

from deploy.integrations.chatgpt import database, heroku_release, upgrade
from deploy.integrations.chatgpt.database import NeonProject, PostgresTarget


class Release(TypedDict):
  version: int
  status: str
  current: bool


class Services:
  """Run the real upgrader against local replies at the subprocess boundary."""

  def __init__(self, tmp_path: Path):
    self.state = tmp_path / "receipts"
    self.shell = subprocess.run
    self.build_env = tmp_path / "build.env"
    self.build_env.write_text('docker() { printf "%s\\n" "$@"; }\n')
    self.events: list[str] = []
    self.delays: list[int] = []
    self.releases: list[Release] = [{"version": 7, "status": "succeeded", "current": True}]
    self.branch: dict[str, str] = {}
    self.case = ""
    self.transfer = ""
    self.error = ""
    self.failures: int | None = None
    self.build_seconds = 0
    self.wait = upgrade.DEFAULT_TOTAL_WAIT_SECONDS

  def upgrade(self, *flags: str):
    if "--total-wait-seconds" in flags:
      self.wait = int(flags[flags.index("--total-wait-seconds") + 1])
    return upgrade.main(
      [
        "0.30.0",
        "--app",
        "example-app",
        "--neon-project",
        "example-project",
        "--state-dir",
        str(self.state),
        *flags,
      ]
    )

  def monotonic(self) -> int:
    return sum(self.delays) + self.build_seconds * self.events.count("build")

  def run(
    self,
    command: tuple[str, ...],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: int,
    **kwargs,
  ):
    assert Path(cwd).is_dir()
    assert kwargs["stdin"] == subprocess.DEVNULL
    tool, *args = command
    owner = env.get("MIGRATION_DATABASE_URL")
    if tool == "pdm" and args[0] != "install":
      assert owner is not None and env["PGCONNECT_TIMEOUT"] == "10"
      event, value = self.database(args, owner, env)
    else:
      assert owner is None and "DATABASE_URL" not in env
      event, value = self.provider(tool, args, timeout)
    self.events.append(event)
    message = ""
    if event == self.transfer and (
      self.failures is None or self.events.count(event) <= self.failures
    ):
      message = self.error + "\n"
    elif event == self.case:
      message = "CLI failure with owner-secret and runtime-secret\n"
    code = int(
      bool(message) or (event == "ready" and json.loads(value)["status"] == "error")
    )
    return subprocess.CompletedProcess(command, code, value + "\n", message)

  def database(self, args: list[str], owner: str, env: dict[str, str]) -> tuple[str, str]:
    if args[2] == "-c" and "current_user" in args[3]:
      assert "SET TRANSACTION READ ONLY" in args[3] and "CORE_RUNTIME_ROLE" in args[3]
      assert "runtime-secret" in owner and "owner-secret" not in owner
      if self.case == "direct":
        assert "statement_timeout" in env["PGOPTIONS"]
      else:
        assert "PGOPTIONS" not in env, "Neon's pooler rejects startup options"
      return "runtime-login", "wrong role" if self.case == "runtime-role" else "ok"
    assert "owner-secret" in owner and "statement_timeout" in env["PGOPTIONS"]
    if args[2] == "-c":
      return "jobs", "active" if self.case == "busy" else "idle"
    if args[-1] == "reconcile-builtins":
      return "reconcile", ""
    assert args[2:5] == ["scripts/container.py", "db", "ready"]
    assert args[5:] == ["--profile", "runtime", "--json"]
    components = ("database", "migration", "roles", "privileges", "catalog")
    drift = self.case in components and "reconcile" not in self.events
    report: dict[str, object] = {
      "format": 1,
      "profile": "runtime",
      "status": "error" if drift else "ok",
      **{name: {"status": "ok"} for name in components},
      "seed": {"status": "not_required"},
    }
    if drift:
      report[self.case] = {"status": "error"}
      report["catalog"] = {"status": "error", "problems": ["owner-secret"]}
    return "ready", json.dumps(report)

  def provider(self, tool: str, args: list[str], timeout: int) -> tuple[str, str]:
    if tool == "bash":
      assert args[0] == str(upgrade.INTEGRATION / "build.sh")
      # Keep the real image composition script. Its only available command is the spy.
      built = self.shell(
        ["/bin/bash", *args],
        env={"PATH": str(self.state.parent), "BASH_ENV": str(self.build_env)},
        capture_output=True,
        check=True,
        text=True,
        timeout=timeout,
      )
      build = built.stdout.splitlines()
      assert build[:3] == ["build", "--platform", "linux/amd64"]
      assert f"CORE_IMAGE={args[1]}" in build and build[-2:] == args[2:]
      return "build", ""
    if tool == sys.executable:
      assert args[:2] == ["-m", "deploy.integrations.chatgpt.heroku"]
      if args[2] == "verify":
        active = next(r["version"] for r in self.releases if r["current"])
        assert args[-2:] == ["--release", str(active)]
        assert args[args.index("--total-wait-seconds") + 1] == str(self.wait)
        assert timeout == self.wait + 90
      return args[2], ""
    if tool == "tar":
      (Path(args[-1]) / "pyproject.toml").write_text('[project]\nversion = "0.30.0"\n')
      return "extract", ""
    if tool == "heroku":
      return args[0], self.heroku(args[0])
    if tool == "neonctl":
      assert self.case != "direct"
      return self.neon(args)
    if tool == "docker":
      revision = "a" * 40
      digest = "sha256:" + "b" * 64
      registry = "sha256:" + "c" * 64
      if args[:2] == ["buildx", "imagetools"]:
        if "Labels" in args[-2]:
          return "revision", revision
        if args[-1].startswith("registry.heroku"):
          return "registry-digest", registry
        bad_tag = self.case == "tag" and args[-1].endswith(":stable")
        return "core-digest", registry if bad_tag else digest
      if args[:2] == ["image", "inspect"]:
        core = (
          "incorrect" if self.case == "composition" else f"ghcr.io/inkcre/impl-py@{digest}"
        )
        labels = {
          "org.opencontainers.image.revision": revision,
          "io.inkcre.chatgpt.core-image": core,
        }
        config = {"Cmd": ["python", "/opt/inkcre-chatgpt/launcher.py"], "Labels": labels}
        image = {"Id": registry, "Os": "linux", "Architecture": "amd64", "Config": config}
        return "image", json.dumps([image])
    assert tool in ("docker", "git", "pdm")
    return args[0], ""

  def heroku(self, action: str) -> str:
    if action == "config:get":
      if self.case == "direct":
        return "postgres://core:runtime-secret@db-pooler.example:11274/inkcre"
      url = "postgres://core:runtime-secret@ep-test-pooler.region.neon.tech/db"
      return url + "-other" if self.case == "wrong-db" else url
    current = self.releases[0]
    reply = ""
    if action == "releases":
      reply = json.dumps(self.releases)
      if current["status"] != "pending":
        return reply
      current["status"] = "succeeded"
    elif action == "container:release" and self.case != action:
      status = "failed" if self.case == "release-failed" else "succeeded"
      self.releases.insert(
        0, {"version": current["version"] + 1, "status": status, "current": False}
      )
    else:
      return reply
    if self.releases[0]["status"] == "succeeded":
      for row in self.releases:
        row["current"] = row is self.releases[0]
    return reply

  def neon(self, args: list[str]) -> tuple[str, str]:
    if "--method" in args:
      options = json.loads(args[-1])
      assert set(options) == {"branch"}
      self.branch = options["branch"]
      assert self.branch["parent_id"] == "br-live"
      operations = [{"status": "failed"}] if self.case == "backup-operation" else []
      if self.case == "backup-pending":
        operations = [{"id": "test-operation", "status": "running"}]
      return "backup", json.dumps(
        {"branch": {"id": "br-recovery"}, "operations": operations}
      )
    if "/operations/test-operation" in args[1]:
      return "backup-operation-read", json.dumps({"operation": {"status": "finished"}})
    if "br-recovery/endpoints" in args[1]:
      endpoints = [{"id": "unexpected"}] if self.case == "compute" else []
      return "backup-endpoints", json.dumps({"endpoints": endpoints})
    if "br-recovery" in args[1]:
      return "backup-read", json.dumps({"branch": self.branch})
    endpoint = {"host": "ep-test.region.neon.tech", "branch_id": "br-live"}
    return "project-endpoints", json.dumps({"endpoints": [endpoint]})


@pytest.fixture
def services(tmp_path, monkeypatch):
  services = Services(tmp_path)
  monkeypatch.setenv(
    "MIGRATION_DATABASE_URL", "postgres://owner:owner-secret@ep-test.region.neon.tech/db"
  )
  monkeypatch.setattr(upgrade.subprocess, "run", services.run)
  clock = SimpleNamespace(sleep=services.delays.append, monotonic=services.monotonic)
  for module in (database, heroku_release, upgrade):
    monkeypatch.setattr(module, "time", clock)
  monkeypatch.setattr(upgrade, "now", lambda: datetime(2026, 12, 25, 9, tzinfo=UTC))
  return services


def test_upgrade_orders_transfer_contract_and_recent_backup(services, capsys):
  assert services.upgrade("--total-wait-seconds", "240") == 0
  assert services.events == [
    "core-digest",
    "revision",
    "core-digest",
    "core-digest",
    "cat-file",
    "archive",
    "extract",
    "build",
    "image",
    "push",
    "registry-digest",
    "pull",
    "image",
    "preflight",
    "install",
    "config:get",
    "project-endpoints",
    "runtime-login",
    "ready",
    "releases",
    "registry-digest",
    "config:get",
    "project-endpoints",
    "runtime-login",
    "jobs",
    "backup",
    "backup-read",
    "backup-endpoints",
    "releases",
    "registry-digest",
    "jobs",
    "container:release",
    "releases",
    "verify",
    "releases",
  ]
  assert services.branch["expires_at"] == "2027-01-01T09:00:00+00:00"
  out = capsys.readouterr().out
  assert "released v8" in out
  assert "heroku releases:rollback v7 --app example-app" in out


def test_direct_postgres_checks_identity_and_reuses_verification(services, monkeypatch):
  services.case = "direct"
  target = "db-pooler.example:11274/inkcre"
  monkeypatch.setenv("MIGRATION_DATABASE_URL", f"postgres://owner:owner-secret@{target}")
  args = [
    "0.30.0",
    "--app",
    "example-app",
    "--state-dir",
    str(services.state),
    "--postgres-target",
  ]
  assert upgrade.main([*args, "other.example:11274/inkcre"]) == 1
  assert "container:release" not in services.events
  assert upgrade.main([*args, target]) == 0
  assert upgrade.main([*args, target]) == 0
  log = services.events
  assert "runtime-login" in log
  assert "project-endpoints" not in log and "backup" not in log
  assert log.count("container:release") == 1
  assert log.count("verify") == 2


def test_pooler_alias_and_option_exception_belong_only_to_neon():
  pooled = "postgres://user@db-pooler.example/test"
  direct = "postgres://user@db.example/test"
  target = PostgresTarget("db-pooler.example:5432/test")
  assert target.resolve(pooled, pooled) == ("db-pooler.example", 5432, "test")
  assert target.supports_options(pooled)
  with pytest.raises(upgrade.UpgradeError):
    target.resolve(direct, pooled)

  project = NeonProject(
    "example", lambda *_: {"endpoints": [{"host": "db.example", "branch_id": "br-live"}]}
  )
  assert project.resolve(direct, pooled) == "br-live"
  assert not project.supports_options(pooled)
  assert project.supports_options(direct)


def test_plan_runs_no_external_commands_and_creates_no_state(services, monkeypatch):
  monkeypatch.delenv("MIGRATION_DATABASE_URL")
  assert services.upgrade("--dry-run") == 0
  assert not services.events
  assert not services.state.exists()


def test_waits_for_neon_before_releasing(services):
  services.case = "backup-pending"
  assert services.upgrade("--skip-push") == 0
  log = services.events
  assert services.delays == [2]
  assert log.index("backup") < log.index("backup-operation-read") < log.index("backup-read")
  assert log.index("backup-read") < log.index("container:release")


@pytest.mark.parametrize(
  ("case", "last", "flags"),
  [
    ("tag", "core-digest", ()),
    ("push", "push", ()),
    ("composition", "image", ("--skip-push",)),
    ("wrong-db", "config:get", ()),
    ("catalog", "ready", ()),
    ("migration", "ready", ("--reconcile-builtins",)),
    ("roles", "ready", ("--reconcile-builtins",)),
    ("privileges", "ready", ("--reconcile-builtins",)),
    ("busy", "jobs", ()),
    ("backup", "backup", ()),
    ("backup-operation", "backup", ()),
    ("compute", "backup-endpoints", ()),
    ("container:release", "releases", ()),
    ("runtime-login", "runtime-login", ()),
    ("runtime-role", "runtime-login", ()),
  ],
)
def test_fails_closed_without_leaking_cli_data(services, capsys, case, last, flags):
  services.case = case
  assert services.upgrade(*flags) == 1
  assert services.events[-1] == last
  out, err = capsys.readouterr()
  assert "Stopped at" in err
  if case == "runtime-login":
    assert str(services.state / "example-app.log") in err
  assert "owner-secret" not in out + err
  assert "runtime-secret" not in out + err
  assert "reconcile" not in services.events
  if case == "container:release":
    assert "Heroku: unknown" in out
    services.case = ""
    assert services.upgrade() == 1
    assert services.events.count("container:release") == 1
  else:
    assert "Heroku: unchanged" in out
    assert "container:release" not in services.events


@pytest.mark.parametrize(
  ("step", "diagnostic"),
  [
    (
      "build",
      "#5 ERROR: failed to copy: httpReadSeeker: failed open: failed to do request: "
      'Get "https://pkg-containers.githubusercontent.com/blob?sig=registry-secret"\n'
      "\nView build details: docker-desktop://dashboard/build/example",
    ),
    ("push", "Put https://registry.heroku.com/v2/blob: read tcp: connection reset by peer"),
    (
      "registry-digest",
      "Head https://registry.heroku.com/v2/manifest: TLS handshake timeout",
    ),
    ("pull", "failed to copy: unexpected EOF"),
    ("pull", "download failed: read tcp: i/o timeout"),
    ("push", "received unexpected HTTP status: 500 Internal Server Error"),
    ("pull", "unexpected status code: 502"),
  ],
)
def test_transfer_resumes_after_a_network_failure(services, capsys, step, diagnostic):
  services.transfer = step
  services.error = diagnostic
  services.failures = 1
  assert services.upgrade() == 0
  commands = services.events
  transfer = commands[commands.index("build") : commands.index("install")]
  for command in ("build", "push", "registry-digest", "pull"):
    assert transfer.count(command) == (2 if command == step else 1)
  assert services.delays == [10]
  out, err = capsys.readouterr()
  assert "registry-secret" not in out + err


def test_build_retries_after_six_minutes_of_tls_timeouts(services, capsys):
  services.transfer = "build"
  services.failures = 8
  services.error = (
    'Head "https://registry-1.docker.io/v2/": net/http: TLS handshake timeout'
  )
  assert services.upgrade() == 0
  assert services.delays == [10, 20, 40, 60, 60, 60, 60, 60]
  assert sum(services.delays) == 370
  assert services.events.count("build") == 9
  progress = [line for line in capsys.readouterr().out.splitlines() if "Retrying" in line]
  assert len(progress) == 8
  for attempt, (line, delay) in enumerate(zip(progress, services.delays, strict=True), 1):
    assert line.startswith(f"build attempt {attempt} failed:")
    assert line.endswith(f"Retrying in {delay}s.")


@pytest.mark.parametrize(("budget", "delays"), [(0, []), (35, [10])])
def test_transfer_budget_includes_command_time(services, budget, delays):
  services.transfer = "build"
  services.error = "read tcp: i/o timeout"
  services.build_seconds = 8
  assert services.upgrade("--transfer-retry-seconds", str(budget)) == 1
  assert services.events.count("build") == len(delays) + 1
  assert services.delays == delays


@pytest.mark.parametrize(
  ("step", "diagnostic", "summary", "delays"),
  [
    ("build", "Dockerfile parse error", "Docker build instructions failed", []),
    (
      "pull",
      "unauthorized: authentication required",
      "registry authentication or authorization failed",
      [],
    ),
    (
      "push",
      "denied: requested access to the resource is denied",
      "registry authentication or authorization failed",
      [],
    ),
    (
      "pull",
      'Get "https://proxy/": x509: certificate signed by unknown authority',
      "registry TLS certificate validation failed",
      [],
    ),
    (
      "pull",
      'failed to do request: Get "https://registry/": unexpected status: 404',
      "registry rejected the HTTP request",
      [],
    ),
    (
      "build",
      "read tcp: connection reset",
      "network connection interrupted or unavailable",
      [10, 20],
    ),
  ],
)
def test_transfer_reports_safe_failure_and_logs_all_attempts(  # noqa: PLR0913
  services, capsys, step, diagnostic, summary, delays
):
  raw_error = f"details: https://user:registry-secret@example.com/blob?sig=registry-secret\n{diagnostic}"
  services.transfer = step
  services.error = raw_error
  assert services.upgrade("--transfer-retry-seconds", "35") == 1
  attempts = len(delays) + 1
  assert services.events.count(step) == attempts
  assert services.events[-1] == step
  assert services.delays == delays
  out, err = capsys.readouterr()
  assert (
    f"Stopped at candidate source and ChatGPT image transfer: {step} exited 1: {summary}."
    in err
  )
  assert ("Retry budget exhausted" in err) == bool(delays)
  assert "registry-secret" not in out + err
  log = services.state / "example-app.log"
  assert str(log) in err
  assert log.read_text().count(raw_error) == attempts
  assert log.stat().st_mode & 0o777 == 0o600


def test_command_errors_are_kept_in_an_owner_only_file(tmp_path, monkeypatch):
  # Exercise the actual subprocess boundary once with an inert, local command.
  monkeypatch.setenv("MIGRATION_DATABASE_URL", "owner-secret")
  monkeypatch.setenv("PGOPTIONS", "should not be inherited")
  args = SimpleNamespace(app="example-app", neon_project="example", state_dir=tmp_path)
  job = upgrade.Upgrade(args)
  probe = """
import os,sys
assert "MIGRATION_DATABASE_URL" not in os.environ and "PGOPTIONS" not in os.environ
sys.exit("CLI failure")
"""
  with pytest.raises(upgrade.UpgradeError, match="exited 1"):
    job.run(sys.executable, "-c", probe, cwd=tmp_path)
  log = tmp_path / "example-app.log"
  assert job.failure_log == log
  assert "CLI failure" in log.read_text()
  assert log.stat().st_mode & 0o777 == 0o600


def test_catalog_repair_is_explicit_and_rechecked(services, capsys):
  services.case = "catalog"
  assert services.upgrade("--skip-push", "--reconcile-builtins") == 0
  log = services.events
  assert "build" not in log and "push" not in log
  assert log[log.index("ready") : log.index("ready") + 4] == [
    "ready",
    "jobs",
    "reconcile",
    "ready",
  ]
  assert "Database catalog: reconciled" in capsys.readouterr().out


@pytest.mark.parametrize(("hour", "minute"), [(23, 45), (0, 30), (11, 45), (12, 30)])
def test_reserved_utc_windows(services, monkeypatch, hour, minute):
  monkeypatch.setattr(
    upgrade, "now", lambda: datetime(2026, 12, 25, hour, minute, tzinfo=UTC)
  )
  assert services.upgrade() == 1
  assert services.events[-1] == "jobs"
  assert "backup" not in services.events


def test_retry_after_failed_verify_does_not_release_again(services, capsys):
  services.case = "verify"
  assert services.upgrade() == 1
  assert "Heroku: released v8" in capsys.readouterr().out
  services.releases.insert(0, {"version": 9, "status": "failed", "current": False})
  services.case = "tag"
  start = len(services.events)
  assert services.upgrade() == 0
  log = services.events
  assert log[start:] == ["releases", "verify", "releases"]
  assert log.count("container:release") == log.count("backup") == 1
  assert log.count("verify") == 2


def test_failed_release_does_not_block_rerun_or_become_rollback(services, capsys):
  services.case = "release-failed"
  assert services.upgrade() == 1
  assert "release v8 failed" in capsys.readouterr().out
  services.case = ""
  assert services.upgrade() == 0
  out = capsys.readouterr().out
  assert "released v9" in out
  assert "releases:rollback v7" in out


def test_waits_for_pending_release_before_capturing_rollback(services, capsys):
  services.releases.insert(0, {"version": 8, "status": "pending", "current": False})
  assert services.upgrade() == 0
  log = services.events
  assert services.delays == [3]
  first = log.index("releases")
  assert log[first : first + 2] == ["releases", "releases"]
  assert "releases:rollback v8" in capsys.readouterr().out
