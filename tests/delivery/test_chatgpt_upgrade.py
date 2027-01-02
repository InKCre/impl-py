from datetime import UTC, datetime
import json
import sys
from types import SimpleNamespace

import pytest

from deploy.integrations.chatgpt import upgrade
from deploy.integrations.chatgpt.database import NeonProject, PostgresTarget


FAKE_CLI = r"""
import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
case = os.environ.get("FAKE_CASE")
state = Path(os.environ["FAKE_STATE"])
revision = "a" * 40
core_digest = "sha256:" + "b" * 64
registry_digest = "sha256:" + "c" * 64
core = "ghcr.io/inkcre/impl-py@" + core_digest
owner = os.environ.get("MIGRATION_DATABASE_URL")
release_file = state / "released"
releases = json.loads(release_file.read_text()) if release_file.exists() else [
  {"version": 7, "status": "succeeded", "current": True},
]

def activate_latest():
  for row in releases:
    row["current"] = row is releases[0]

if tool == "docker":
  assert owner is None
  if args[:2] == ["buildx", "imagetools"]:
    if "Labels" in args[-2]:
      event, value = "revision", revision
    elif args[-1].startswith("registry.heroku"):
      event, value = "registry-digest", registry_digest
    else:
      event, value = "core-digest", core_digest
      if case == "tag" and args[-1].endswith(":stable"):
        value = registry_digest
  elif args[:2] == ["image", "inspect"]:
    event = "image"
    value = json.dumps([{
      "Id": registry_digest, "Os": "linux", "Architecture": "amd64",
      "Config": {
        "Cmd": ["python", "/opt/inkcre-chatgpt/launcher.py"],
        "Labels": {
          "org.opencontainers.image.revision": revision,
          "io.inkcre.chatgpt.core-image": core if case != "composition" else "incorrect",
        },
      },
    }])
  else:
    event, value = args[0], ""
elif tool == "git":
  event, value = args[0], ""
elif tool == "tar":
  event, value = "extract", ""
  (Path(args[-1]) / "pyproject.toml").write_text('[project]\nversion = "0.30.0"\n')
elif tool == "verify":
  event, value = args[2], ""
  assert owner is None
  if event == "verify":
    active = next(row["version"] for row in releases if row["current"])
    assert args[-2:] == ["--release", str(active)]
elif tool == "heroku":
  event, value = args[0], ""
  assert owner is None
  if event == "config:get":
    value = "postgres://core:runtime-secret@ep-test-pooler.region.neon.tech/db"
    if case == "direct":
      value = "postgres://core:runtime-secret@db-pooler.example:11274/inkcre"
    if case == "wrong-db":
      value += "-other"
  elif event == "releases":
    value = json.dumps(releases)
    if releases[0]["status"] == "pending":
      releases[0]["status"] = "succeeded"
      activate_latest()
      release_file.write_text(json.dumps(releases))
  elif event == "container:release" and case != "container:release":
    status = "failed" if case == "release-failed" else "succeeded"
    releases.insert(0, {
      "version": releases[0]["version"] + 1, "status": status, "current": False,
    })
    if status == "succeeded":
      activate_latest()
    release_file.write_text(json.dumps(releases))
elif tool == "neonctl":
  assert owner is None
  if "--method" in args:
    event = "backup"
    options = json.loads(args[-1])
    assert set(options) == {"branch"}
    assert options["branch"]["parent_id"] == "br-live"
    (state / "branch").write_text(json.dumps(options["branch"]))
    operations = [{"status": "failed"}] if case == "backup-operation" else []
    if case == "backup-pending":
      operations = [{"id": "test-operation", "status": "running"}]
    value = json.dumps({"branch": {"id": "br-recovery"}, "operations": operations})
  elif "/operations/test-operation" in args[1]:
    event = "backup-operation-read"
    value = json.dumps({"operation": {"status": "finished"}})
  elif "br-recovery/endpoints" in args[1]:
    event = "backup-endpoints"
    value = json.dumps({"endpoints": [{"id": "unexpected"}] if case == "compute" else []})
  elif "br-recovery" in args[1]:
    event = "backup-read"
    value = json.dumps({"branch": json.loads((state / "branch").read_text())})
  else:
    event = "project-endpoints"
    endpoint = {"host": "ep-test.region.neon.tech", "branch_id": "br-live"}
    value = json.dumps({"endpoints": [endpoint]})
elif tool == "pdm":
  if args[0] == "install":
    event, value = "install", ""
    assert owner is None
  elif args[2] == "-c" and "current_user" in args[3]:
    assert "SET TRANSACTION READ ONLY" in args[3]
    assert "CORE_RUNTIME_ROLE" in args[3]
    assert "runtime-secret" in owner and "owner-secret" not in owner
    assert ("PGOPTIONS" in os.environ) == (case == "direct")
    event, value = "runtime-login", "wrong role" if case == "runtime-role" else "ok"
  else:
    assert "owner-secret" in owner
    assert "statement_timeout" in os.environ["PGOPTIONS"]
    if args[2] == "-c":
      event, value = "jobs", "active" if case == "busy" else "idle"
    elif args[-1] == "reconcile-builtins":
      event, value = "reconcile", ""
      (state / "reconciled").touch()
    else:
      assert args[2:5] == ["scripts/container.py", "db", "ready"]
      assert args[5:] == ["--profile", "runtime", "--json"]
      components = ("database", "migration", "roles", "privileges", "catalog")
      drift = case in components and not (state / "reconciled").exists()
      report = {
        "format": 1, "profile": "runtime", "status": "error" if drift else "ok",
        **{name: {"status": "ok"} for name in components},
        "seed": {"status": "not_required"},
      }
      if drift:
        report["catalog"] = {"status": "error", "problems": ["owner-secret"]}
        report[case]["status"] = "error"
      event, value = "ready", json.dumps(report)
else:
  raise AssertionError(tool)
with (state / "events").open("a") as log:
  print(event, file=log)
print(value, flush=True)
if "--hold-admission" in args:
  assert "pg_try_advisory_xact_lock" in args[3]
  sys.stdin.read()
if event == os.environ.get("FAKE_TRANSFER_STEP"):
  limit = os.environ.get("FAKE_TRANSFER_FAILURES")
  attempts = (state / "events").read_text().splitlines().count(event)
  if limit is None or attempts <= int(limit):
    sys.exit(os.environ["FAKE_TRANSFER_ERROR"])
if event == case:
  sys.exit("CLI failure with owner-secret and runtime-secret")
if event == "ready" and json.loads(value)["status"] == "error":
  sys.exit(1)
"""


@pytest.fixture
def fake_services(tmp_path, monkeypatch):
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  fake = bin_dir / "fake"
  fake.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
  fake.chmod(0o700)
  for cli in ("docker", "git", "tar", "heroku", "neonctl", "pdm", "verify"):
    (bin_dir / cli).symlink_to(fake)
  monkeypatch.setenv("PATH", f"{bin_dir}:{upgrade.os.environ['PATH']}")
  monkeypatch.setenv("FAKE_STATE", str(tmp_path))
  monkeypatch.setenv(
    "MIGRATION_DATABASE_URL", "postgres://owner:owner-secret@ep-test.region.neon.tech/db"
  )
  run = upgrade.Upgrade.run

  def fake_verify(self, executable, *args, **kwargs):
    if executable == sys.executable:
      executable = str(bin_dir / "verify")
      if args[2] == "verify":
        total = self.args.total_wait_seconds
        assert args[args.index("--total-wait-seconds") + 1] == str(total)
        assert kwargs["timeout"] == total + 90
    return run(self, executable, *args, **kwargs)

  monkeypatch.setattr(upgrade.Upgrade, "run", fake_verify)
  monkeypatch.setattr(upgrade, "now", lambda: datetime(2026, 12, 25, 9, tzinfo=UTC))
  return tmp_path


def run_upgrade(tmp, *flags):
  return upgrade.main(
    [
      "0.30.0",
      "--app",
      "example-app",
      "--neon-project",
      "example-project",
      "--state-dir",
      str(tmp / "receipts"),
      *flags,
    ]
  )


def events(tmp):
  return (tmp / "events").read_text().splitlines()


@pytest.fixture
def transfer_clock(monkeypatch):
  delays = []
  clock = SimpleNamespace(delays=delays, sleep=delays.append, monotonic=lambda: sum(delays))
  monkeypatch.setattr(upgrade, "time", clock)
  return clock


def test_upgrade_orders_transfer_contract_and_recent_backup(fake_services, capsys):
  tmp = fake_services
  assert run_upgrade(tmp, "--total-wait-seconds", "240") == 0
  assert events(tmp) == [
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
  backup = json.loads((tmp / "branch").read_text())
  assert backup["expires_at"] == "2027-01-01T09:00:00+00:00"
  out = capsys.readouterr().out
  assert "released v8" in out
  assert "heroku releases:rollback v7 --app example-app" in out


def test_direct_postgres_checks_identity_and_reuses_verification(
  fake_services, monkeypatch
):
  tmp = fake_services
  monkeypatch.setenv("FAKE_CASE", "direct")
  (tmp / "bin" / "neonctl").unlink()
  monkeypatch.setenv("PATH", f"{tmp / 'bin'}:{upgrade.os.defpath}")
  target = "db-pooler.example:11274/inkcre"
  monkeypatch.setenv("MIGRATION_DATABASE_URL", f"postgres://owner:owner-secret@{target}")
  args = [
    "0.30.0",
    "--app",
    "example-app",
    "--state-dir",
    str(tmp / "receipts"),
    "--postgres-target",
  ]
  assert upgrade.main([*args, "other.example:11274/inkcre"]) == 1
  assert "container:release" not in events(tmp)
  assert upgrade.main([*args, target]) == 0
  assert upgrade.main([*args, target]) == 0
  log = events(tmp)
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


def test_plan_runs_no_external_commands_and_creates_no_state(fake_services, monkeypatch):
  tmp = fake_services
  monkeypatch.delenv("MIGRATION_DATABASE_URL")
  assert run_upgrade(tmp, "--dry-run") == 0
  assert not (tmp / "events").exists()
  assert not (tmp / "receipts").exists()


def test_waits_for_neon_before_releasing(fake_services, monkeypatch):
  monkeypatch.setenv("FAKE_CASE", "backup-pending")
  assert run_upgrade(fake_services, "--skip-push") == 0
  log = events(fake_services)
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
def test_fails_closed_without_leaking_cli_data(  # noqa: PLR0913
  fake_services, monkeypatch, capsys, case, last, flags
):
  tmp = fake_services
  monkeypatch.setenv("FAKE_CASE", case)
  assert run_upgrade(tmp, *flags) == 1
  assert events(tmp)[-1] == last
  out, err = capsys.readouterr()
  assert "Stopped at" in err
  assert "owner-secret" not in out + err
  assert "runtime-secret" not in out + err
  assert "reconcile" not in events(tmp)
  if case == "container:release":
    assert "Heroku: unknown" in out
    monkeypatch.delenv("FAKE_CASE")
    assert run_upgrade(tmp) == 1
    assert events(tmp).count("container:release") == 1
  else:
    assert "Heroku: unchanged" in out
    assert "container:release" not in events(tmp)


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
def test_transfer_resumes_after_a_network_failure(  # noqa: PLR0913
  fake_services, monkeypatch, capsys, transfer_clock, step, diagnostic
):
  tmp = fake_services
  monkeypatch.setenv("FAKE_TRANSFER_STEP", step)
  monkeypatch.setenv("FAKE_TRANSFER_ERROR", diagnostic)
  monkeypatch.setenv("FAKE_TRANSFER_FAILURES", "1")
  assert run_upgrade(tmp) == 0
  commands = events(tmp)
  transfer = commands[commands.index("build") : commands.index("install")]
  for command in ("build", "push", "registry-digest", "pull"):
    assert transfer.count(command) == (2 if command == step else 1)
  assert transfer_clock.delays == [10]
  out, err = capsys.readouterr()
  assert "registry-secret" not in out + err


def test_build_retries_after_six_minutes_of_tls_timeouts(
  fake_services, monkeypatch, capsys, transfer_clock
):
  monkeypatch.setenv("FAKE_TRANSFER_STEP", "build")
  monkeypatch.setenv("FAKE_TRANSFER_FAILURES", "8")
  monkeypatch.setenv(
    "FAKE_TRANSFER_ERROR",
    'Head "https://registry-1.docker.io/v2/": net/http: TLS handshake timeout',
  )
  assert run_upgrade(fake_services) == 0
  assert transfer_clock.delays == [10, 20, 40, 60, 60, 60, 60, 60]
  assert sum(transfer_clock.delays) == 370
  assert events(fake_services).count("build") == 9
  progress = [line for line in capsys.readouterr().out.splitlines() if "Retrying" in line]
  assert len(progress) == 8
  for attempt, (line, delay) in enumerate(
    zip(progress, transfer_clock.delays, strict=True), 1
  ):
    assert line.startswith(f"build attempt {attempt} failed:")
    assert line.endswith(f"Retrying in {delay}s.")


@pytest.mark.parametrize(("budget", "delays"), [(0, []), (35, [10])])
def test_transfer_budget_includes_command_time(
  fake_services, monkeypatch, transfer_clock, budget, delays
):
  tmp = fake_services
  monkeypatch.setenv("FAKE_TRANSFER_STEP", "build")
  monkeypatch.setenv("FAKE_TRANSFER_ERROR", "read tcp: i/o timeout")
  transfer_clock.monotonic = lambda: (
    sum(transfer_clock.delays) + 8 * events(tmp).count("build")
  )
  assert run_upgrade(tmp, "--transfer-retry-seconds", str(budget)) == 1
  assert events(tmp).count("build") == len(delays) + 1
  assert transfer_clock.delays == delays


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
  fake_services, monkeypatch, capsys, transfer_clock, step, diagnostic, summary, delays
):
  tmp = fake_services
  raw_error = f"details: https://user:registry-secret@example.com/blob?sig=registry-secret\n{diagnostic}"
  monkeypatch.setenv("FAKE_TRANSFER_STEP", step)
  monkeypatch.setenv("FAKE_TRANSFER_ERROR", raw_error)
  assert run_upgrade(tmp, "--transfer-retry-seconds", "35") == 1
  attempts = len(delays) + 1
  assert events(tmp).count(step) == attempts
  assert events(tmp)[-1] == step
  assert transfer_clock.delays == delays
  out, err = capsys.readouterr()
  assert (
    f"Stopped at candidate source and ChatGPT image transfer: {step} exited 1: {summary}."
    in err
  )
  assert ("Retry budget exhausted" in err) == bool(delays)
  assert "registry-secret" not in out + err
  log = tmp / "receipts" / "example-app.log"
  assert str(log) in err
  assert log.read_text().count(raw_error) == attempts
  assert log.stat().st_mode & 0o777 == 0o600


def test_command_errors_are_kept_in_an_owner_only_file(fake_services, monkeypatch, capsys):
  tmp = fake_services
  monkeypatch.setenv("FAKE_CASE", "runtime-login")
  assert run_upgrade(tmp) == 1
  log = tmp / "receipts" / "example-app.log"
  assert str(log) in capsys.readouterr().err
  assert "CLI failure" in log.read_text()
  assert log.stat().st_mode & 0o777 == 0o600


def test_catalog_repair_is_explicit_and_rechecked(fake_services, monkeypatch, capsys):
  tmp = fake_services
  monkeypatch.setenv("FAKE_CASE", "catalog")
  assert run_upgrade(tmp, "--skip-push", "--reconcile-builtins") == 0
  log = events(tmp)
  assert "build" not in log and "push" not in log
  assert log[log.index("ready") : log.index("ready") + 4] == [
    "ready",
    "jobs",
    "reconcile",
    "ready",
  ]
  assert "Database catalog: reconciled" in capsys.readouterr().out


@pytest.mark.parametrize(("hour", "minute"), [(23, 45), (0, 30), (11, 45), (12, 30)])
def test_reserved_utc_windows(fake_services, monkeypatch, hour, minute):
  monkeypatch.setattr(
    upgrade, "now", lambda: datetime(2026, 12, 25, hour, minute, tzinfo=UTC)
  )
  assert run_upgrade(fake_services) == 1
  assert events(fake_services)[-1] == "jobs"
  assert "backup" not in events(fake_services)


def test_retry_after_failed_verify_does_not_release_again(
  fake_services, monkeypatch, capsys
):
  tmp = fake_services
  monkeypatch.setenv("FAKE_CASE", "verify")
  assert run_upgrade(tmp) == 1
  assert "Heroku: released v8" in capsys.readouterr().out
  releases = tmp / "released"
  releases.write_text(
    json.dumps(
      [
        {"version": 9, "status": "failed", "current": False},
        *json.loads(releases.read_text()),
      ]
    )
  )
  monkeypatch.setenv("FAKE_CASE", "tag")
  start = len(events(tmp))
  assert run_upgrade(tmp) == 0
  log = events(tmp)
  assert log[start:] == ["releases", "verify", "releases"]
  assert log.count("container:release") == log.count("backup") == 1
  assert log.count("verify") == 2


def test_failed_release_does_not_block_rerun_or_become_rollback(
  fake_services, monkeypatch, capsys
):
  tmp = fake_services
  monkeypatch.setenv("FAKE_CASE", "release-failed")
  assert run_upgrade(tmp) == 1
  assert "release v8 failed" in capsys.readouterr().out
  monkeypatch.delenv("FAKE_CASE")
  assert run_upgrade(tmp) == 0
  out = capsys.readouterr().out
  assert "released v9" in out
  assert "releases:rollback v7" in out


def test_waits_for_pending_release_before_capturing_rollback(
  fake_services, monkeypatch, capsys
):
  tmp = fake_services
  (tmp / "released").write_text(
    json.dumps(
      [
        {"version": 8, "status": "pending", "current": False},
        {"version": 7, "status": "succeeded", "current": True},
      ]
    )
  )
  monkeypatch.setattr(upgrade.time, "sleep", lambda _: None)
  assert run_upgrade(tmp) == 0
  log = events(tmp)
  first = log.index("releases")
  assert log[first : first + 2] == ["releases", "releases"]
  assert "releases:rollback v8" in capsys.readouterr().out
