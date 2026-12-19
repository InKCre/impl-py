"""Exercise Neon recovery branch expiration against a local CLI stub."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).parents[1] / "scripts/automation/production_maintenance.sh"
BRANCH: dict[str, object] = {
  "id": "br-backup",
  "name": "core-py-maintenance-41",
  "parent_id": "br-production",
  "parent_lsn": "0/AB12CD34",
  "default": False,
  "protected": False,
}


@pytest.fixture
def neon_stub(tmp_path: Path) -> dict[str, str]:
  curl = tmp_path / "curl"
  curl.write_text(
    """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
method = args[args.index('--request') + 1] if '--request' in args else 'GET'
path = args[-1].removeprefix('https://console.neon.tech/api/v2/projects/project-1')
calls_file = Path(os.environ['NEON_CALLS'])
calls = json.loads(calls_file.read_text()) if calls_file.exists() else []
request_body = json.loads(args[args.index('--data') + 1]) if '--data' in args else None
responses = json.loads(os.environ['NEON_RESPONSES'])
index = len(calls)
calls.append({'method': method, 'path': path, 'body': request_body})
calls_file.write_text(json.dumps(calls))
expected_method, expected_path, response = responses[index]
assert (method, path) == (expected_method, expected_path), (method, path)
if response is None:
  raise SystemExit(28)
status = response.pop('_status', 200)
if response.get('branch', {}).get('expires_at') == 'requested':
  patch = next(call for call in calls if call['method'] == 'PATCH')
  response['branch']['expires_at'] = patch['body']['branch']['expires_at']
if '--output' in args:
  Path(args[args.index('--output') + 1]).write_text(json.dumps(response))
  print(status, end='')
elif status == 200:
  print(json.dumps(response))
else:
  print(f'curl: HTTP {status}', file=sys.stderr)
  raise SystemExit(22)
""",
    encoding="utf-8",
  )
  curl.chmod(0o755)
  return {
    **os.environ,
    "PATH": f"{tmp_path}:{os.environ['PATH']}",
    "TMPDIR": str(tmp_path),
    "NEON_API_KEY": "test-only-secret",
    "NEON_BRANCH_ID": "br-production",
    "NEON_PROJECT_ID": "project-1",
    "GITHUB_RUN_ID": "41",
    "BACKUP_BRANCH_ID": "br-backup",
    "BACKUP_BRANCH_LSN": "0/AB12CD34",
    "NEON_CALLS": str(tmp_path / "calls.json"),
    "GITHUB_OUTPUT": str(tmp_path / "github-output.txt"),
    "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
  }


def _expire(
  environment: dict[str, str],
  responses: list[tuple[str, str, dict[str, object] | None]],
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
  result = subprocess.run(  # noqa: S603 - exercise the automation script with a local API stub.
    ["bash", str(SCRIPT), "expire-backup-branch"],
    check=False,
    capture_output=True,
    text=True,
    timeout=20,
    env={**environment, "NEON_RESPONSES": json.dumps(responses)},
  )
  calls = json.loads(Path(environment["NEON_CALLS"]).read_text(encoding="utf-8"))
  return result, calls


def _verified_branch(
  branch: dict[str, object],
) -> list[tuple[str, str, dict[str, object] | None]]:
  return [
    ("GET", "/branches/br-backup", {"branch": branch}),
    ("GET", "/branches/br-backup/endpoints", {"endpoints": []}),
  ]


def test_expiration_targets_only_current_recovery_branch_for_seven_days(
  neon_stub: dict[str, str],
) -> None:
  started = datetime.now(UTC)
  result, calls = _expire(
    neon_stub,
    [
      *_verified_branch(BRANCH),
      ("PATCH", "/branches/br-backup", {"operations": [{"id": "op-expire"}]}),
      ("GET", "/operations/op-expire", {"operation": {"status": "finished"}}),
      ("GET", "/branches/br-backup", {"branch": {**BRANCH, "expires_at": "requested"}}),
    ],
  )

  assert result.returncode == 0, result.stderr
  assert len(calls) == 5
  patch_body = calls[2]["body"]
  assert isinstance(patch_body, dict)
  expiration = patch_body["branch"]["expires_at"]
  assert patch_body == {"branch": {"expires_at": expiration}}
  retention = timedelta(days=7)
  assert started + retention - timedelta(seconds=1) <= datetime.fromisoformat(expiration)
  assert datetime.fromisoformat(expiration) <= datetime.now(UTC) + retention
  output = Path(neon_stub["GITHUB_OUTPUT"]).read_text(encoding="utf-8")
  assert output == f"backup_branch_expires_at={expiration}\n"
  assert expiration in Path(neon_stub["GITHUB_STEP_SUMMARY"]).read_text()


def test_second_call_preserves_the_confirmed_expiration(neon_stub: dict[str, str]) -> None:
  expiration = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
  result, calls = _expire(
    neon_stub,
    _verified_branch({**BRANCH, "expires_at": expiration}),
  )

  assert result.returncode == 0, result.stderr
  assert [call["method"] for call in calls] == ["GET", "GET"]
  output = Path(neon_stub["GITHUB_OUTPUT"]).read_text(encoding="utf-8")
  assert output == f"backup_branch_expires_at={expiration}\n"


@pytest.mark.parametrize(
  ("field", "value"),
  [
    ("name", "core-py-maintenance-40"),
    ("parent_id", "br-other"),
    ("parent_lsn", "0/9876"),
    ("default", True),
    ("protected", True),
  ],
)
def test_expiration_refuses_a_branch_that_is_not_the_current_backup(
  neon_stub: dict[str, str], field: str, value: object
) -> None:
  result, calls = _expire(
    neon_stub,
    [("GET", "/branches/br-backup", {"branch": {**BRANCH, field: value}})],
  )

  assert result.returncode != 0
  assert "does not match the expected unprotected backup" in result.stderr
  assert [call["method"] for call in calls] == ["GET"]


def test_expiration_refuses_a_backup_with_compute(neon_stub: dict[str, str]) -> None:
  result, calls = _expire(
    neon_stub,
    [
      ("GET", "/branches/br-backup", {"branch": BRANCH}),
      ("GET", "/branches/br-backup/endpoints", {"endpoints": [{"id": "ep-recovery"}]}),
    ],
  )

  assert result.returncode != 0
  assert "has no compute endpoints" in result.stderr
  assert [call["method"] for call in calls] == ["GET", "GET"]


@pytest.mark.parametrize(
  ("response", "message"),
  [
    (None, "outcome is unknown"),
    ({"_status": 403, "code": "forbidden", "message": "permission denied"}, "HTTP 403"),
  ],
)
def test_expiration_reports_patch_errors_without_retry(
  neon_stub: dict[str, str], response: dict[str, object] | None, message: str
) -> None:
  result, calls = _expire(
    neon_stub,
    [*_verified_branch(BRANCH), ("PATCH", "/branches/br-backup", response)],
  )

  assert result.returncode != 0
  assert message in result.stderr
  assert "test-only-secret" not in result.stderr
  assert [call["method"] for call in calls] == ["GET", "GET", "PATCH"]
  assert not Path(neon_stub["GITHUB_OUTPUT"]).exists()


def test_expiration_requires_neon_to_confirm_the_written_value(
  neon_stub: dict[str, str],
) -> None:
  result, _ = _expire(
    neon_stub,
    [
      *_verified_branch(BRANCH),
      ("PATCH", "/branches/br-backup", {"operations": []}),
      ("GET", "/branches/br-backup", {"branch": BRANCH}),
    ],
  )

  assert result.returncode != 0
  assert "did not confirm expiration" in result.stderr
  assert not Path(neon_stub["GITHUB_OUTPUT"]).exists()
