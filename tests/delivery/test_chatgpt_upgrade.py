from datetime import UTC, datetime
import json
import sys

import pytest

from deploy.integrations.chatgpt import upgrade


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
    assert args[-2:] == ["--release", "8"]
elif tool == "heroku":
  event, value = args[0], ""
  assert owner is None
  if event == "config:get":
    value = "postgres://core:runtime-secret@ep-test-pooler.region.neon.tech/db"
    if case == "wrong-db":
      value += "-other"
  elif event == "releases:info":
    version = 8 if (state / "released").exists() else 7
    value = json.dumps({"version": version, "status": "succeeded"})
  elif event == "container:release" and case != "container:release":
    (state / "released").touch()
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
  else:
    assert "owner-secret" in owner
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
print(value)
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


def test_upgrade_orders_transfer_contract_and_recent_backup(fake_services, capsys):
  tmp = fake_services
  assert run_upgrade(tmp) == 0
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
    "config:get",
    "project-endpoints",
    "install",
    "ready",
    "releases:info",
    "registry-digest",
    "config:get",
    "project-endpoints",
    "jobs",
    "backup",
    "backup-read",
    "backup-endpoints",
    "releases:info",
    "registry-digest",
    "jobs",
    "container:release",
    "releases:info",
    "verify",
    "releases:info",
  ]
  backup = json.loads((tmp / "branch").read_text())
  assert backup["expires_at"] == "2027-01-01T09:00:00+00:00"
  out = capsys.readouterr().out
  assert "released v8" in out
  assert "heroku releases:rollback v7 --app example-app" in out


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
    ("container:release", "container:release", ()),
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
  monkeypatch.delenv("FAKE_CASE")
  assert run_upgrade(tmp) == 0
  log = events(tmp)
  assert log.count("container:release") == log.count("backup") == 1
  assert log.count("verify") == 2
