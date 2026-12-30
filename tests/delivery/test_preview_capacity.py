import json
import os
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/automation/preview_database.sh"


@pytest.mark.parametrize(
  ("used", "reuse", "allowed"), [(7, False, True), (8, False, False), (10, True, True)]
)
def test_preview_reserves_maintenance_and_restore_slots(tmp_path, used, reuse, allowed):
  name = "preview/core-py/pr-123"
  branches = [{"name": f"branch-{i}"} for i in range(used)]
  if reuse:
    branches[-1]["name"] = name
  curl = tmp_path / "curl"
  curl.write_text(
    """#!/usr/bin/env bash
case "${!#}" in
  */branches*cursor=next) echo "$PAGE_TWO" ;;
  */branches*) echo "$PAGE_ONE" ;;
  */projects/test) echo '{"project":{"owner":{"branches_limit":10}}}' ;;
  *) exit 1 ;;
esac
"""
  )
  curl.chmod(0o700)
  result = subprocess.run(  # noqa: S603 - run the repository script with a fake curl
    ["bash", str(SCRIPT), "prepare"],
    env={
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "NEON_API_KEY": "unused",
      "NEON_PROJECT_ID": "test",
      "NEON_BRANCH_NAME": name,
      "PAGE_ONE": json.dumps({"branches": branches[:4], "pagination": {"next": "next"}}),
      "PAGE_TWO": json.dumps({"branches": branches[4:]}),
    },
    check=False,
    capture_output=True,
    text=True,
  )
  assert (result.returncode == 0) == allowed, result.stderr
  if allowed:
    assert result.stdout.startswith("expires_at=")
  else:
    assert "Keep 2 slots" in result.stderr
