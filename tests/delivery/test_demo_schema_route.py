"""Choose the delivery path before provisioning roles or stopping the live Demo."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
from threading import Thread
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
  "mode,readiness,attempt,expected",
  [
    ("regular", "wrong_privileges", 1, "regular"),
    ("maintenance", "ready", 1, "maintenance"),
    ("maintenance", "cold_start", 1, "maintenance"),
    ("maintenance", "wrong_privileges", 1, None),
    ("maintenance", "wrong_revision", 1, None),
    ("maintenance", "ready", 2, None),
  ],
)
def test_plan_checks_the_installed_contract_only_for_maintenance(
  tmp_path, mode, readiness, attempt, expected
):
  for program, body in {
    "heroku": 'test "$1" = config && echo "{}"',
    "docker": 'echo "$REPORT"',
  }.items():
    path = tmp_path / program
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
  data = inventory()
  if mode == "regular":
    data["candidate_migration_heads"] = data["current_migration_heads"]
  reported_heads = data["current_migration_heads"]
  if readiness == "wrong_revision":
    reported_heads = data["candidate_migration_heads"]
  health = {
    "status": "ready",
    "database": {
      "status": "ok",
      "migration": {"current": reported_heads},
      "privileges": {"status": "error" if readiness == "wrong_privileges" else "ok"},
    },
  }
  requests = []

  class ReadinessHandler(BaseHTTPRequestHandler):
    def do_GET(self):
      requests.append(self.path)
      if readiness == "cold_start" and len(requests) == 1:
        status, body = 503, {"status": "not_ready"}
      else:
        status, body = 200, health
      self.send_response(status)
      self.end_headers()
      self.wfile.write(json.dumps(body).encode())

  output = tmp_path / "outputs"
  with HTTPServer(("127.0.0.1", 0), ReadinessHandler) as server:
    server_thread = Thread(target=server.serve_forever)
    server_thread.start()
    try:
      result = subprocess.run(  # noqa: S603 - exercise the script with local HTTP.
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
          "WEB_URL": f"http://127.0.0.1:{server.server_port}/",
          "PLAN_DEMO_DELIVERY": "true",
          "GITHUB_RUN_ATTEMPT": str(attempt),
          "GITHUB_OUTPUT": str(output),
          "REPORT": json.dumps({"inventory": data, "route": demo_route(data)}),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
      )
    finally:
      server.shutdown()
      server_thread.join()

  if mode == "maintenance" and attempt == 1:
    assert requests == ["/readyz"] * (2 if readiness == "cold_start" else 1)
  else:
    assert requests == []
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
