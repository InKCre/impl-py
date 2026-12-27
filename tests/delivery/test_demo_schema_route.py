"""Choose the delivery path before provisioning roles or stopping the live Demo."""

import asyncio
import json
import uuid

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from scripts.automation.production_preflight import demo_route
from tests.delivery.command_stubs import run_script, stub

CORE = str(uuid.uuid4())
SCRIPT = "production_maintenance.sh"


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
async def test_plan_checks_the_installed_contract_only_for_maintenance(
  tmp_path, mode, readiness, attempt, expected
):
  stub(tmp_path / "heroku", '#!/bin/sh\ntest "$1" = config && echo "{}"\n')
  stub(tmp_path / "docker", '#!/bin/sh\necho "$REPORT"\n')
  # Keep curl's real retry against the local 503, shortening only its first delay.
  shell = tmp_path / "bash_env"
  shell.write_text('curl() { command curl "$@" --retry-delay 0; }\n')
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

  async def ready(request):
    requests.append(request.path_qs)
    if readiness == "cold_start" and len(requests) == 1:
      return web.json_response({"status": "not_ready"}, status=503)
    return web.json_response(health)

  output = tmp_path / "outputs"
  app = web.Application()
  app.router.add_get("/{path:.*}", ready)
  async with TestServer(app) as server:
    result = await asyncio.to_thread(
      run_script,
      tmp_path,
      SCRIPT,
      "read-only-inventory",
      timeout=20,
      env={
        "BASH_ENV": str(shell),
        "HEROKU_API_KEY": "test",
        "HEROKU_APP_NAME": "core",
        "POSTGREST_APP_NAME": "rest",
        "MIGRATION_DATABASE_URL": "test",
        "APP_DATABASE_IDENTITY_URL": "test",
        "HEAD_SHA": "a" * 40,
        "CORE_IMAGE_DIGEST": "test",
        "WEB_URL": str(server.make_url("/")),
        "PLAN_DEMO_DELIVERY": "true",
        "GITHUB_RUN_ATTEMPT": str(attempt),
        "GITHUB_OUTPUT": str(output),
        "REPORT": json.dumps({"inventory": data, "route": demo_route(data)}),
      },
    )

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
  stub(tmp_path / "heroku", '#!/bin/sh\necho "$@" >> "$CALLS"\n')
  calls = tmp_path / "calls"
  run_script(
    tmp_path,
    SCRIPT,
    "resume-before-migration",
    env={
      "HEROKU_API_KEY": "test",
      "HEROKU_APP_NAME": "core",
      "POSTGREST_APP_NAME": "rest",
      "CALLS": str(calls),
    },
  ).check_returncode()
  assert calls.read_text().splitlines() == [
    "ps:scale web=1:eco --app core",
    "ps:scale web=1:eco --app rest",
  ]
