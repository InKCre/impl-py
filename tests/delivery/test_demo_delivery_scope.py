"""Check automatic Demo decisions against real Git trees and isolated GitHub responses."""

import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "InKCre/impl-py"
SERVER = "https://github.com"


def _git(repository: Path, *args: str) -> str:
  return subprocess.check_output(  # noqa: S603 - fixed Git executable in a temporary repository.
    ["git", *args], cwd=repository, text=True
  ).strip()


@pytest.mark.parametrize(
  "scenario,required",
  [
    ("docs-only", False),
    ("legacy-gh", False),
    ("maintenance-baseline", False),
    ("unapplied-runtime", True),
    ("readme-runtime-input", True),
    ("runtime-renamed-into-docs", True),
    ("failed-delivery", True),
    ("unverifiable-delivery", True),
  ],
)
def test_automatic_demo_uses_last_actual_delivery(tmp_path, scenario, required):
  repository = tmp_path / "source"
  repository.mkdir()
  _git(repository, "init", "--quiet")
  _git(repository, "config", "user.name", "Test")
  _git(repository, "config", "user.email", "test@example.com")
  _git(repository, "config", "commit.gpgsign", "false")
  (repository / "docs").mkdir()
  (repository / "runtime.py").write_text("old runtime\n")
  _git(repository, "add", ".")
  _git(repository, "commit", "--quiet", "-m", "successful deployment")
  baseline = _git(repository, "rev-parse", "HEAD")
  if scenario == "unapplied-runtime":
    (repository / "runtime.py").write_text("new runtime\n")
    _git(repository, "add", "runtime.py")
    _git(repository, "commit", "--quiet", "-m", "superseded before its deployment")
  if scenario == "runtime-renamed-into-docs":
    (repository / "runtime.py").rename(repository / "docs/renamed.md")
  if scenario == "readme-runtime-input":
    (repository / "README.md").write_text("included in Core image\n")
  (repository / "docs/updated.md").write_text("delivery guidance\n")
  (repository / "CONTRIBUTING.md").write_text("repository guidance\n")
  _git(repository, "add", "-A")
  _git(repository, "commit", "--quiet", "-m", "current main")
  head = _git(repository, "rev-parse", "HEAD")

  github = tmp_path / "github"
  api = github / "repos" / REPOSITORY / "actions"
  (api / "runs").mkdir(parents=True)
  (api / "jobs").mkdir()
  job_ids = [(4, 44), (3, 33), (2, 22), (1, 11)]
  (github / "graphql").write_text(
    "".join(f"{SERVER}/{REPOSITORY}/actions/runs/{run}/job/{job}\n" for run, job in job_ids)
  )
  (api / "runs/3").write_text(".github/workflows/extension-publish.yml\n")
  (api / "runs/2").write_text(".github/workflows/production-deploy.yml\n")
  maintenance = scenario == "maintenance-baseline"
  workflow_name = "production-maintenance" if maintenance else "production-deploy"
  (api / "runs/1").write_text(f".github/workflows/{workflow_name}.yml\n")
  (api / "jobs/22").write_text(
    json.dumps(
      {
        "run_id": 2,
        "conclusion": "failure" if scenario == "failed-delivery" else "success",
        "steps": [{"name": "Deliver production", "conclusion": "skipped"}],
      }
    )
  )
  delivery_step = (
    "Migrate, release, and probe exact production images"
    if maintenance
    else "Deliver production"
  )
  (api / "jobs/11").write_text(
    json.dumps(
      {
        "run_id": 1,
        "conclusion": "success",
        "steps": [{"name": delivery_step, "conclusion": "success"}],
      }
    )
  )
  (api / "job-11-logs").write_text(
    "2026-12-06T07:15:48.4093676Z \x1b[36;1mcolored runner output\x1b[0m\n"
    "2026-12-06T07:15:48.4093676Z "
    "##[start-action display=Probe production peers;id=delivery.__run_4]\n"
    f"2026-12-06T07:15:48.4126027Z   HEAD_SHA: {baseline}\n"
    "2026-12-06T07:16:31.4061589Z ##[end-action id=delivery.__run_4;outcome=success]\n"
    f"2026-12-06T07:16:31.4095317Z   HEAD_SHA: {head}\n"
  )
  gh = tmp_path / "gh"
  gh.write_text(
    "#!/bin/sh\n"
    'test "$1" = api || exit 1\n'
    'if [ "$2" = --help ]; then\n'
    '  if [ "$GH_ESCAPE_FLAG_AVAILABLE" = true ]; then\n'
    "    echo --allow-escape-sequences\n"
    "  fi\n"
    "  exit 0\n"
    "fi\n"
    'if [ "$2" = "repos/InKCre/impl-py/actions/jobs/11/logs" ]; then\n'
    '  test "$GH_LOGS_AVAILABLE" = true || exit 1\n'
    '  if [ "$GH_ESCAPE_FLAG_AVAILABLE" = true ]; then\n'
    '    if [ "${3-}" != --allow-escape-sequences ]; then\n'
    "      echo 'the response contains terminal escape sequences' >&2\n"
    "      exit 1\n"
    "    fi\n"
    '  elif [ "$#" != 2 ]; then\n'
    "    exit 2\n"
    "  fi\n"
    '  cat "$GH_FIXTURE/repos/InKCre/impl-py/actions/job-11-logs"\n'
    "else\n"
    '  cat "$GH_FIXTURE/$2"\n'
    "fi\n"
  )
  gh.chmod(0o700)
  output = tmp_path / "output"
  result = subprocess.run(  # noqa: S603 - fixed repository script with an isolated GitHub API shim.
    ["bash", str(ROOT / "scripts/automation/demo_delivery_scope.sh")],
    cwd=repository,
    env={
      **os.environ,
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "GH_FIXTURE": str(github),
      "GH_ESCAPE_FLAG_AVAILABLE": str(scenario != "legacy-gh").lower(),
      "GH_LOGS_AVAILABLE": str(scenario != "unverifiable-delivery").lower(),
      "GH_TOKEN": "fixture-only",
      "GITHUB_OUTPUT": str(output),
      "GITHUB_REPOSITORY": REPOSITORY,
      "GITHUB_RUN_ID": "4",
      "GITHUB_SERVER_URL": SERVER,
      "HEAD_SHA": head,
    },
    capture_output=True,
    check=False,
    text=True,
  )

  assert result.returncode == 0, result.stderr
  assert "\x1b" not in result.stdout + result.stderr
  values = dict(line.split("=", 1) for line in output.read_text().splitlines())
  assert values["required"] == str(required).lower()
  if scenario in ("failed-delivery", "unverifiable-delivery"):
    assert "baseline" not in values
  else:
    assert values["baseline"] == baseline
