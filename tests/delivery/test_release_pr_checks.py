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
    head="$PR_HEAD"
    if test -f "$APPROVED" && test "$CHANGE_PR" = yes; then
      head=changed
    fi
    jq -n --arg head "$head" '{number: 42, createdAt: "2026-12-25T00:09:00Z",
        headRefOid: $head, isCrossRepository: false}' ;;
  'pr list --head release/next --state open --limit 2 '*)
    other_pr=no
    if test "$OTHER_PR" = yes ||
      { test "$OTHER_PR" = after_approval && test -f "$APPROVED"; }; then
      other_pr=yes
    fi
    jq -n --arg head "$PR_HEAD" --arg other_pr "$other_pr" '
      [{number: 42, baseRefName: "main", headRefOid: $head, isCrossRepository: false}]
      | if $other_pr == "yes" then . + [.[0] | .number = 43 | .baseRefName = "staging"]
        else . end' ;;
  'api graphql --paginate '*)
    test "$4 $5 $6 $7 $8 $9" = "-f owner=example -f repo=core -f head=$HEAD" || exit 89
    # An installed app's organization can block this field with an IP allow list.
    case "${11}" in *'app {'*) echo 'gh: IP allow list enabled' >&2; exit 1 ;; esac
    if test -f "$POLLS"; then
      polls="$(cat "$POLLS")"
    else
      polls=0
    fi
    printf '%s' "$((polls + 1))" > "$POLLS"
    shift 11
    test "$1" = --jq || exit 89
    jq -c --argjson polls "$polls" --arg stagger "$STAGGER" '
      map(select($stagger != "yes" or .id > 3 or (.id - 1) * 4 <= $polls))
      | map({workflowRun: {databaseId: .id}})
      | . + [{workflowRun: null}]
      | {data: {repository: {object: {checkSuites: {nodes: .}}}}}
    ' <<EOF | jq -r "$2"
$RUNS
EOF
    ;;
  'api repos/example/core/actions/runs/'*)
    id="${2##*/}"
    ids=""
    if test -f "$APPROVED" && test "$STICKY" != yes; then
      ids="$(awk -F/ '{print $(NF-1)}' "$APPROVED")"
    fi
    polls="$(cat "$POLLS")"
    jq -ce --arg id "$id" --arg ids "$ids" --arg flap "$FLAP" --argjson polls "$polls" '
      .[] | select((.id | tostring) == $id)
      | if ($ids | split("\n") | index($id)) != null
        then .status = "queued" | .conclusion = null else . end
      | if $flap == "yes" and $polls < 20 and $polls % 2 == 0
        then .status = "requested" else . end' <<EOF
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
  (tmp_path / "bash_env").write_text("""sleep() { SECONDS=$((SECONDS + 120)); }
jq() {
  if [[ "${FAIL_WAITING_IDS:-}" == yes &&
        "$2" == '.[] | select(.waiting) | .id | numbers' ]]; then
    echo 2
    echo "jq: failed to extract waiting IDs" >&2
    return 5
  fi
  command jq "$@"
}
""")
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


def approval(fake_dir, runs, **scenario):
  log = fake_dir / "approved"
  result = subprocess.run(  # noqa: S603
    ["bash", str(SCRIPT), HEAD],
    env={
      "PATH": f"{fake_dir}:{os.environ['PATH']}",
      "GH_REPO": REPO,
      "HEAD": HEAD,
      "PR_HEAD": HEAD,
      "RUNS": json.dumps(runs),
      "APPROVED": str(log),
      "POLLS": str(fake_dir / "polls"),
      "BASH_ENV": str(fake_dir / "bash_env"),
      **scenario,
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
  result, ids = approval(fake_github, selected_runs(), PR_HEAD="b" * 40)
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
  assert "10-minute inactivity limit" in result.stderr
  assert "ci.yml: run 8, status=in_progress, conclusion=none" in result.stderr
  assert (
    "branching-database.yml: run 2, status=completed, conclusion=action_required"
    in result.stderr
  )
  assert "preview-build.yml: not found" in result.stderr
  assert ids == []


def test_reports_approval_api_rejection_without_starting_more_runs(fake_github):
  result, ids = approval(fake_github, selected_runs(), FAIL_ID="2")
  assert result.returncode != 0
  assert ids == ["2"]


def test_approval_request_is_not_success_until_runs_leave_waiting(fake_github):
  result, ids = approval(fake_github, selected_runs(), STICKY="yes")
  assert result.returncode != 0
  assert "leave approval" in result.stderr
  assert ids == ["2", "3"]


def test_progress_extends_the_wait_beyond_the_initial_window(fake_github):
  runs = [run_data(index, workflow) for index, workflow in enumerate(WORKFLOWS, 1)]
  result, ids = approval(fake_github, runs, STAGGER="yes")
  assert result.returncode == 0, result.stderr
  assert ids == ["1", "2", "3"]


def test_revalidates_pr_before_each_approval(fake_github):
  result, ids = approval(fake_github, selected_runs(), CHANGE_PR="yes")
  assert result.returncode != 0
  assert "PR changed" in result.stderr
  assert ids == ["2"]


def test_waits_for_pr_links_when_another_base_shares_the_head(fake_github):
  result, ids = approval(fake_github, selected_runs(), OTHER_PR="yes")
  assert result.returncode != 0
  assert "branching-database.yml: not found" in result.stderr
  assert ids == []


def test_approves_runs_linked_to_main_pr_when_head_is_shared(fake_github):
  runs = [
    run_data(index, workflow, pull_requests=[{"number": 42}])
    for index, workflow in enumerate(WORKFLOWS, 1)
  ]
  runs.append(run_data(4, "ci.yml"))
  result, ids = approval(fake_github, runs, OTHER_PR="yes")
  assert result.returncode == 0, result.stderr
  assert ids == ["1", "2", "3"]


def test_rechecks_unlinked_scope_before_each_approval(fake_github):
  result, ids = approval(fake_github, selected_runs(), OTHER_PR="after_approval")
  assert result.returncode != 0
  assert "preview-build.yml: not found" in result.stderr
  assert ids == ["2"]


def test_stops_at_total_limit_even_when_state_keeps_changing(fake_github):
  result, ids = approval(fake_github, [run_data(1, "ci.yml")], FLAP="yes")
  assert result.returncode != 0
  assert "30-minute total limit" in result.stderr
  assert int((fake_github / "polls").read_text()) == 15
  assert ids == []


def test_reports_waiting_id_extraction_failure(fake_github):
  result, ids = approval(fake_github, selected_runs(), FAIL_WAITING_IDS="yes")
  assert result.returncode == 5
  assert "Failed to read waiting pull_request run IDs" in result.stderr
  assert ids == []
