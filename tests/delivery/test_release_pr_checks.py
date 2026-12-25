import json
import os
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/automation/release_pr_checks.sh"
HEAD = "a" * 40
REPO = "example/core"
WORKFLOWS = ("ci.yml", "branching-database.yml", "preview-build.yml")


def run_data(run_id, workflow, **fields):
  return {
    "id": run_id,
    "path": f".github/workflows/{workflow}",
    "event": "pull_request",
    "head_sha": HEAD,
    "head_branch": "release/next",
    "head_repository": {"full_name": REPO},
    "created_at": "2026-12-25T00:10:00Z",
    "pull_requests": [],
    "status": "completed",
    "conclusion": "action_required",
    **fields,
  }


@pytest.fixture
def fake_github(tmp_path):
  cli = tmp_path / "gh"
  cli.write_text("""#!/bin/sh
case "$*" in
  'pr list --base main --head release/next --state open '*)
    jq -n --arg head "$PR_HEAD"       '{number: 42, createdAt: "2026-12-25T00:09:00Z",
        headRefOid: $head, isCrossRepository: false}' ;;
  'api --method GET repos/example/core/actions/runs '*)
    test "$5 $6 $7 $8" = '-f event=pull_request -f branch=release/next' || exit 89
    ids=""
    if test -f "$APPROVED" && test "$STICKY" != yes; then
      ids="$(awk -F/ '{print $(NF-1)}' "$APPROVED")"
    fi
    jq --arg ids "$ids" 'map(if (.id | tostring) as $id |
      ($ids | split("\n") | index($id)) != null
      then .status = "queued" | .conclusion = null else . end)' <<EOF
$RUNS
EOF
    ;;
  'api --method POST repos/example/core/actions/runs/'*'/approve')
    printf '%s\n' "$4" >> "$APPROVED"
    test "${4#*/runs/}" != "${FAIL_ID:-never}/approve" ;;
  *) exit 88 ;;
esac
""")
  cli.chmod(0o700)
  (tmp_path / "sleep").symlink_to("/usr/bin/true")
  return tmp_path


def selected_runs():
  return [
    *(run_data(index, workflow) for index, workflow in enumerate(WORKFLOWS, 1)),
    run_data(4, "ci.yml", head_sha="b" * 40),
    run_data(5, "ci.yml", event="workflow_dispatch"),
    run_data(6, "ci.yml", head_repository={"full_name": "fork/core"}),
    run_data(7, "extra.yml"),
    run_data(
      8, "ci.yml", status="in_progress", conclusion=None, pull_requests=[{"number": 42}]
    ),
    run_data(9, "ci.yml", created_at="2026-12-25T00:08:59Z"),
    run_data(10, "ci.yml", pull_requests=[{"number": 41}]),
  ]


def approval(fake_dir, runs, *, head=HEAD, fail_id="", sticky=""):
  log = fake_dir / "approved"
  result = subprocess.run(  # noqa: S603
    ["bash", str(SCRIPT), HEAD],
    env={
      "PATH": f"{fake_dir}:{os.environ['PATH']}",
      "GH_REPO": REPO,
      "PR_HEAD": head,
      "RUNS": json.dumps(runs),
      "APPROVED": str(log),
      "FAIL_ID": fail_id,
      "STICKY": sticky,
    },
    capture_output=True,
    text=True,
    check=False,
  )
  ids = (
    [path.split("/")[-2] for path in log.read_text().splitlines()] if log.exists() else []
  )
  return result, ids


def test_starts_only_waiting_original_pr_runs_for_current_head(fake_github):
  result, ids = approval(fake_github, selected_runs())
  assert result.returncode == 0, result.stderr
  assert ids == ["2", "3"]


def test_does_not_approve_if_open_pr_points_to_another_head(fake_github):
  result, ids = approval(fake_github, selected_runs(), head="b" * 40)
  assert result.returncode != 0
  assert "does not point" in result.stderr
  assert ids == []


def test_missing_workflow_does_not_leave_a_partially_started_set(fake_github):
  runs = [
    run for run in selected_runs() if run["path"] != ".github/workflows/preview-build.yml"
  ]
  result, ids = approval(fake_github, runs)
  assert result.returncode != 0
  assert "Timed out" in result.stderr
  assert ids == []


def test_reports_approval_api_rejection_without_starting_more_runs(fake_github):
  result, ids = approval(fake_github, selected_runs(), fail_id="2")
  assert result.returncode != 0
  assert ids == ["2"]


def test_approval_request_is_not_success_until_runs_leave_waiting(fake_github):
  result, ids = approval(fake_github, selected_runs(), sticky="yes")
  assert result.returncode != 0
  assert "leave approval" in result.stderr
  assert ids == ["2", "3"]
