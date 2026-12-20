"""Exercise the Demo database gate with the candidate's real readiness format."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from app.database_contract.readiness import ContractReadiness


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/automation/production_delivery.sh"


def report(problem=None, **changes):
  return ContractReadiness(
    profile="runtime",
    components={
      "database": {"status": "ok", "environment": "production"},
      "migration": {"status": "ok", "current": ["same"], "expected": ["same"]},
      "roles": {"status": "ok"},
      "privileges": {"status": "ok"},
      "catalog": (
        {"status": "error", "problems": [problem]}
        if problem
        else {"status": "ok", "problems": []}
      ),
      "seed": {"status": "not_required"},
      **changes,
    },
  ).as_dict()


def prepare(tmp_path, before, after=None, *, route="regular", reconcile_status=0):
  docker = tmp_path / "docker"
  docker.write_text("""#!/bin/sh
case "$*" in
  *' db ready '*)
    echo ready >> "$CALLS"
    if test -e "$SYNC"; then echo "$AFTER"; exit "$AFTER_STATUS"; fi
    echo "$BEFORE"; exit "$BEFORE_STATUS" ;;
  *' db reconcile-builtins')
    echo reconcile >> "$CALLS"; touch "$SYNC"; exit "$RECONCILE_STATUS" ;;
  *' scripts/rebind_database_url.py '*) echo rebind >> "$CALLS"; echo test ;;
  *) exit 88 ;;
esac
""")
  docker.chmod(0o700)
  calls = tmp_path / "calls"
  output = tmp_path / "outputs"
  after = after or before
  result = subprocess.run(  # noqa: S603 - run the repository script with isolated Docker.
    ["bash", str(SCRIPT), "prepare-database"],
    env={
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "HEAD_SHA": "a" * 40,
      "CORE_DATABASE_PASSWORD": "test",
      "POSTGREST_DATABASE_PASSWORD": "test",
      "MIGRATION_DATABASE_URL": "test",
      "POOLED_OWNER_DATABASE_URL": "test",
      "DEMO_ROUTE": route,
      "GITHUB_OUTPUT": str(output),
      "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
      "CALLS": str(calls),
      "SYNC": str(tmp_path / "sync"),
      "BEFORE": json.dumps(before),
      "BEFORE_STATUS": "0" if before["status"] == "ok" else "1",
      "AFTER": json.dumps(after),
      "AFTER_STATUS": "0" if after["status"] == "ok" else "1",
      "RECONCILE_STATUS": str(reconcile_status),
    },
    capture_output=True,
    text=True,
    check=False,
  )
  assert output.exists() == (result.returncode == 0)
  return result, calls.read_text().splitlines()


@pytest.mark.parametrize(
  "problem", ["ai_dialects:core.openai-responses.v1", "job_types:example"]
)
def test_sync_only_drifted_catalog_and_recheck_before_rebinding(tmp_path, problem):
  result, calls = prepare(tmp_path, report(problem), report())
  assert result.returncode == 0, result.stderr
  assert calls == ["ready", "reconcile", "ready", "rebind", "rebind"]
  assert problem in (tmp_path / "summary").read_text()


def test_no_catalog_write_for_ready_database(tmp_path):
  result, calls = prepare(tmp_path, report())
  assert result.returncode == 0, result.stderr
  assert calls == ["ready", "rebind", "rebind"]


@pytest.mark.parametrize(
  "route, changes",
  [
    ("maintenance", {}),
    ("", {}),
    ("regular", {"database": {"status": "ok", "environment": "preview"}}),
    (
      "regular",
      {"migration": {"status": "error", "current": ["old"], "expected": ["new"]}},
    ),
    ("regular", {"roles": {"status": "error"}}),
    ("regular", {"privileges": {"status": "error"}}),
    ("regular", {"unexpected": {"status": "error"}}),
  ],
)
def test_no_sync_outside_regular_demo_or_on_mixed_failure(tmp_path, route, changes):
  result, calls = prepare(tmp_path, report("storage_types:http", **changes), route=route)
  assert result.returncode != 0
  assert calls == ["ready"]
  assert "storage_types:http" in (tmp_path / "summary").read_text()


def test_unknown_report_does_not_authorize_catalog_writes(tmp_path):
  result, calls = prepare(tmp_path, report("job_types:example") | {"format": 999})
  assert result.returncode != 0
  assert calls == ["ready"]


@pytest.mark.parametrize("status", [0, 1])
def test_stop_on_reconcile_failure_or_persistent_mismatch(tmp_path, status):
  result, calls = prepare(tmp_path, report("job_types:example"), reconcile_status=status)
  assert result.returncode != 0
  assert calls == ["ready", "reconcile"] + ([] if status else ["ready"])
