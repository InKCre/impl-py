"""Choose the delivery path before provisioning roles or stopping the live Demo."""

import json
import os
from pathlib import Path
import subprocess
import uuid

import pytest

from scripts.automation.production_preflight import demo_route


CORE = str(uuid.uuid4())
SCRIPT = (
  Path(__file__).resolve().parents[2] / "scripts/automation/production_maintenance.sh"
)


def inventory(current: str = "93e5dab244ce", target: str = "02eb7591050f") -> dict:
  return {
    "database_contract": {"environment": "production"},
    "current_migration_heads": [current],
    "candidate_migration_heads": [target],
    "core_peer_id": CORE,
    "peers": [{"id": CORE, "lease_active": True}],
    "active_jobs": [],
  }


@pytest.mark.parametrize(
  "current,target",
  [
    ("b59a17259db2", "93e5dab244ce"),
    ("93e5dab244ce", "02eb7591050f"),
    ("b59a17259db2", "02eb7591050f"),
  ],
)
def test_forward_migrations_and_following_version_pr(current, target):
  assert demo_route(inventory(current, target)) == "maintenance"
  assert demo_route(inventory(target, target)) == "regular"


@pytest.mark.parametrize(
  "patch",
  [
    {"current_migration_heads": []},
    {"current_migration_heads": ["unknown"]},
    {"current_migration_heads": ["93e5dab2"]},
    {"current_migration_heads": ["93e5dab244ce", "02eb7591050f"]},
    {"candidate_migration_heads": ["93e5dab244ce", "02eb7591050f"]},
    {
      "current_migration_heads": ["02eb7591050f"],
      "candidate_migration_heads": ["93e5dab244ce"],
    },
    {
      "current_migration_heads": ["f47ccfed5bc1"],
      "candidate_migration_heads": ["1b7ce2f8145a"],
    },
    {"database_contract": {"environment": "preview"}},
    {"active_jobs": [{"status": "running"}]},
    {"peers": [{"id": str(uuid.uuid4()), "lease_active": True}]},
  ],
)
def test_refuse_unexpected_database_or_busy_maintenance(patch):
  with pytest.raises(ValueError):
    demo_route(inventory() | patch)


@pytest.mark.parametrize(
  "mode,healthy,attempt,expected",
  [
    ("regular", False, 1, "regular"),
    ("maintenance", True, 1, "maintenance"),
    ("maintenance", False, 1, None),
    ("maintenance", True, 2, None),
  ],
)
def test_plan_checks_the_installed_contract_only_for_maintenance(
  tmp_path, mode, healthy, attempt, expected
):
  for program, body in {
    "heroku": 'test "$1" = config && echo "{}"',
    "docker": 'echo "$REPORT"',
    "curl": 'echo called > "$CURL_LOG"; echo "$HEALTH"',
  }.items():
    path = tmp_path / program
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
  data = inventory()
  if mode == "regular":
    data["candidate_migration_heads"] = data["current_migration_heads"]
  health = {
    "status": "ready",
    "database": {
      "status": "ok",
      "migration": {"current": data["current_migration_heads"]},
      "privileges": {"status": "ok" if healthy else "error"},
    },
  }
  output, log = tmp_path / "outputs", tmp_path / "curl-called"
  result = subprocess.run(  # noqa: S603 - exercise the checked-in script with isolated tools
    ["bash", str(SCRIPT), "read-only-inventory"],
    env={
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "HEROKU_API_KEY": "test",
      "HEROKU_APP_NAME": "core",
      "POSTGREST_APP_NAME": "rest",
      "MIGRATION_DATABASE_URL": "test",
      "APP_DATABASE_IDENTITY_URL": "test",
      "HEAD_SHA": "a" * 40,
      "CORE_IMAGE_DIGEST": "test",
      "WEB_URL": "https://demo.invalid/",
      "PLAN_DEMO_DELIVERY": "true",
      "GITHUB_RUN_ATTEMPT": str(attempt),
      "GITHUB_OUTPUT": str(output),
      "REPORT": json.dumps({"inventory": data, "route": demo_route(data)}),
      "HEALTH": json.dumps(health),
      "CURL_LOG": str(log),
    },
    capture_output=True,
    text=True,
    check=False,
  )
  assert log.exists() == (mode == "maintenance")
  if expected is None:
    assert result.returncode != 0
    assert not output.exists()
  else:
    assert result.returncode == 0, result.stderr
    assert output.read_text().splitlines() == [f"route={expected}", "revision=93e5dab244ce"]


def test_pre_migration_recovery_restores_only_the_original_eco_pair(tmp_path):
  heroku = tmp_path / "heroku"
  heroku.write_text('#!/bin/sh\necho "$@" >> "$CALLS"\n')
  heroku.chmod(0o755)
  calls = tmp_path / "calls"
  subprocess.run(  # noqa: S603 - use a disposable Heroku command
    ["bash", str(SCRIPT), "resume-before-migration"],
    env={
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "HEROKU_API_KEY": "test",
      "HEROKU_APP_NAME": "core",
      "POSTGREST_APP_NAME": "rest",
      "CALLS": str(calls),
    },
    check=True,
  )
  assert calls.read_text().splitlines() == [
    "ps:scale web=1:eco --app core",
    "ps:scale web=1:eco --app rest",
  ]
