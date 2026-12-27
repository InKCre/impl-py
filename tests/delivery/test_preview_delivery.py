"""Exercise partial delivery reporting without provider credentials or shared state."""

import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _run(script: str, command: str, environment: dict[str, str]):
  return subprocess.run(  # noqa: S603 - runs a fixed repository script with isolated provider shims.
    ["bash", str(ROOT / "scripts/automation" / script), command],
    env=environment,
    capture_output=True,
    text=True,
    check=False,
  )


def test_failed_migration_keeps_observed_heads_and_reports_partial_delivery(tmp_path):
  binaries = tmp_path / "bin"
  binaries.mkdir()
  observed = {
    "status": "error",
    "contract": {"revision": "candidate-contract"},
    "migration": {"current": ["removed-revision"], "expected": ["candidate-head"]},
    "database": {"status": "error"},
  }
  docker = binaries / "docker"
  docker.write_text(
    "#!/bin/sh\n"
    'case "$*" in\n'
    f"  *' db ready '*) printf '%s\\n' '{json.dumps(observed)}' ;;\n"
    "  *' db init '*) echo 'missing revision' >&2; exit 17 ;;\n"
    "  *) echo 'unexpected provider operation' >&2; exit 88 ;;\n"
    "esac\n"
  )
  docker.chmod(0o700)
  heroku = binaries / "heroku"
  releases = json.dumps(
    [{"version": 7, "status": "succeeded", "description": "Previous web"}]
  )
  heroku.write_text(f"#!/bin/sh\nprintf '%s\\n' '{releases}'\n")
  heroku.chmod(0o700)
  output = tmp_path / "outputs"
  environment = {
    **os.environ,
    "PATH": f"{binaries}:{os.environ['PATH']}",
    "GITHUB_OUTPUT": str(output),
    "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    "HEAD_SHA": "a" * 40,
    "PR_NUMBER": "123",
    "CORE_DATABASE_PASSWORD": "secret-not-for-report",
    "POSTGREST_DATABASE_PASSWORD": "secret-not-for-report",
    "MIGRATION_DATABASE_URL": "secret-not-for-report",
  }
  failed = _run("preview_delivery.sh", "converge-database", environment)
  assert failed.returncode == 17
  values = dict(line.split("=", 1) for line in output.read_text().splitlines())
  assert json.loads(values["database_before"])["migration"] == observed["migration"]
  assert json.loads(values["database_after"])["migration"] == observed["migration"]
  assert "runtime_database_url" not in values

  runtime_report = _run(
    "preview_delivery.sh",
    "summarize",
    {
      **environment,
      "DATABASE_BEFORE": values["database_before"],
      "DATABASE_AFTER": values["database_after"],
      "DATABASE_RESULT": "failure",
      "RUNTIME_AUTH_RESULT": "skipped",
      "RELEASE_RESULT": "skipped",
      "ADVERTISEMENT_RESULT": "skipped",
      "PROBE_RESULT": "skipped",
    },
  )
  assert runtime_report.returncode == 0, runtime_report.stderr
  candidate_report = _run(
    "preview_workflow.sh",
    "summarize",
    {
      **environment,
      "REGISTRY_RESULT": "success",
      "REGISTRY_SNAPSHOT": "https://snapshot.pages.dev",
      "DELIVERY_RESULT": "failure",
    },
  )
  assert candidate_report.returncode == 0, candidate_report.stderr
  summary = (tmp_path / "summary").read_text()
  assert "数据库初始化：`failure`" in summary
  assert "运行时角色登录：`skipped`" in summary
  assert "进程 release：`skipped`" in summary
  assert "removed-revision" in summary
  assert '"version":7' in summary
  assert "https://snapshot.pages.dev" in summary
  assert "secret-not-for-report" not in summary + failed.stdout + failed.stderr


@pytest.mark.parametrize(
  "paths,changed_files,scenario,required",
  [
    (["tests/a.py", "tests/b.py"], 2, None, "false"),
    (["tests/a.py", "app/main.py"], 2, None, "true"),
    (["tests/a.py"], 1, "rename-from-app", "true"),
    (["scripts/source.py"], 1, None, "true"),
    (["tests/a.py"], 3001, None, "true"),
    (["tests/a.py"], 1, "head", "true"),
    (["tests/a.py"], 1, "base", "true"),
    (["tests/a.py"], 1, "api-failure", "true"),
    ([], 0, None, "true"),
  ],
)
def test_preview_skips_only_a_complete_stable_tests_only_diff(
  tmp_path, paths, changed_files, scenario, required
):
  pull = {
    "state": "open",
    "head": {"sha": "a" * 40, "repo": {"full_name": "InKCre/impl-py"}},
    "base": {
      "sha": "b" * 40,
      "ref": "main",
      "repo": {"full_name": "InKCre/impl-py"},
    },
    "changed_files": changed_files,
  }
  (tmp_path / "before.json").write_text(json.dumps(pull))
  if scenario in ("head", "base"):
    pull[scenario]["sha"] = "c" * 40
  (tmp_path / "after.json").write_text(json.dumps(pull))
  pages = [[{"filename": path}] for path in paths]
  if scenario == "rename-from-app":
    pages[0][0]["previous_filename"] = "app/main.py"
  (tmp_path / "files.json").write_text(json.dumps(pages))
  binary = tmp_path / "gh"
  binary.write_text(
    "#!/bin/sh\n"
    'cd "$GH_SCOPE_FIXTURE" || exit 1\n'
    'case "$*" in\n'
    '  *"/files?"*) [ "$GH_SCOPE_FAILURE" = false ] || exit 17; cat files.json ;;\n'
    "  *) if [ -e called ]; then cat after.json; "
    "else touch called; cat before.json; fi ;;\n"
    "esac\n"
  )
  binary.chmod(0o700)
  output = tmp_path / "output"
  result = _run(
    "preview_workflow.sh",
    "application-required",
    {
      **os.environ,
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "GH_SCOPE_FIXTURE": str(tmp_path),
      "GH_SCOPE_FAILURE": str(scenario == "api-failure").lower(),
      "GH_TOKEN": "fixture-only",
      "GITHUB_REPOSITORY": "InKCre/impl-py",
      "GITHUB_OUTPUT": str(output),
      "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
      "HEAD_SHA": "a" * 40,
      "BASE_SHA": "b" * 40,
      "PR_NUMBER": "123",
    },
  )
  assert result.returncode == 0, result.stderr
  assert output.read_text() == f"required={required}\n"


@pytest.mark.parametrize(
  "scenario,expected",
  [
    ("current", "deploy"),
    ("full", "deploy"),
    ("no-label", None),
    ("superseded", None),
    ("fork", None),
    ("without-artifact", None),
    ("closed", "cleanup"),
  ],
)
def test_preview_resolution_follows_github_pr_state_and_exact_artifact(
  tmp_path, scenario, expected
):
  head = "a" * 40
  name = f"python-preview-{head}-2"
  repository = {"full_name": "InKCre/impl-py"}
  fixtures = {
    "run": {
      "name": "Preview application build",
      "path": ".github/workflows/preview-build.yml",
      "event": "pull_request",
      "conclusion": "success",
      "run_attempt": 2,
      "head_sha": head,
      "head_branch": "candidate",
      "repository": repository,
      "head_repository": repository
      if scenario != "fork"
      else {"full_name": "fork/impl-py"},
      "pull_requests": [],
    },
    "pulls": [
      [
        {
          "number": 123,
          "labels": []
          if scenario == "no-label"
          else [{"name": "preview-postgrest" if scenario == "full" else "preview"}],
          "state": "closed" if scenario == "closed" else "open",
          "head": {
            "sha": "b" * 40 if scenario == "superseded" else head,
            "ref": "candidate",
            "repo": repository,
          },
          "base": {"ref": "main", "repo": repository},
        }
      ]
    ],
    "artifacts": {
      "artifacts": [{"name": name, "expired": False}]
      if scenario not in ("without-artifact", "closed")
      else [],
    },
  }
  for fixture, payload in fixtures.items():
    (tmp_path / fixture).write_text(json.dumps(payload))
  binary = tmp_path / "gh"
  binary.write_text(
    "#!/bin/sh\n"
    'cd "$PREVIEW_FIXTURES" || exit 1\n'
    'case "$*" in\n'
    '  *"actions/runs/42/artifacts"*) cat artifacts ;;\n'
    '  *"actions/runs/42") cat run ;;\n'
    '  *"/pulls "*) cat pulls ;;\n'
    "  *) exit 89 ;;\n"
    "esac\n"
  )
  binary.chmod(0o700)
  output = tmp_path / "outputs"
  result = _run(
    "preview_workflow.sh",
    "resolve-run",
    {
      **os.environ,
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "PREVIEW_FIXTURES": str(tmp_path),
      "GITHUB_OUTPUT": str(output),
      "GH_TOKEN": "fixture-token",
      "GITHUB_REPOSITORY": repository["full_name"],
      "RUN_ID": "42",
      "RUN_ATTEMPT": "2",
      "PR_NUMBER": "",
    },
  )
  assert result.returncode == 0, result.stderr
  if expected is None:
    assert not output.exists()
    return
  resolved = dict(line.split("=", 1) for line in output.read_text().splitlines())
  expected_values = {"operation": expected, "pull_number": "123"}
  if expected == "deploy":
    expected_values.update(
      head_sha=head,
      artifact_name=name,
      preview_mode="full" if scenario == "full" else "core",
    )
  assert resolved == expected_values


@pytest.mark.parametrize(
  "scenario,exit_code,selected",
  [
    ("current", 0, "true"),
    ("closed", 0, "false"),
    ("removed", 0, "false"),
    ("downgraded", 0, "false"),
    ("superseded", 0, "false"),
    ("wrong-repository", 5, None),
    ("wrong-base", 5, None),
    ("api-failure", 17, None),
  ],
)
def test_recheck_skips_only_a_confirmed_obsolete_preview(
  tmp_path, scenario, exit_code, selected
):
  repository = {"full_name": "InKCre/impl-py"}
  fixture = {
    "labels": [] if scenario == "removed" else [{"name": "preview"}],
    "state": "closed" if scenario == "closed" else "open",
    "head": {
      "sha": ("b" if scenario == "superseded" else "a") * 40,
      "repo": {"full_name": "other/repository"}
      if scenario == "wrong-repository"
      else repository,
    },
    "base": {"ref": "other" if scenario == "wrong-base" else "main", "repo": repository},
  }
  pull = tmp_path / "pull.json"
  pull.write_text(json.dumps(fixture))
  gh = tmp_path / "gh"
  gh.write_text(
    "#!/bin/sh\n"
    'test "$1 $2" = "api repos/InKCre/impl-py/pulls/123" || exit 88\n'
    '[ "$PREVIEW_CASE" != api-failure ] || exit 17\n'
    'cat "$PREVIEW_PULL"\n'
  )
  gh.chmod(0o700)
  output = tmp_path / "output"
  outcome = _run(
    "github_delivery.sh",
    "preview-current",
    {
      **os.environ,
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "PREVIEW_CASE": scenario,
      "PREVIEW_MODE": "full" if scenario == "downgraded" else "core",
      "PREVIEW_PULL": str(pull),
      "GH_TOKEN": "fixture-only",
      "GITHUB_REPOSITORY": repository["full_name"],
      "GITHUB_OUTPUT": str(output),
      "HEAD_SHA": "a" * 40,
      "PR_NUMBER": "123",
    },
  )
  if selected is None:
    assert outcome.returncode != 0
    if scenario == "api-failure":
      assert outcome.returncode == exit_code
    assert not output.exists()
  else:
    assert outcome.returncode == exit_code, outcome.stderr
    assert output.read_text() == f"selected={selected}\n"


@pytest.fixture
def preview_checks(tmp_path):
  repository = {"full_name": "InKCre/impl-py"}
  head = "a" * 40
  (tmp_path / "pull.json").write_text(
    json.dumps(
      {
        "state": "open",
        "labels": [{"name": "preview"}],
        "base": {"ref": "main", "repo": repository},
        "head": {"sha": head, "repo": repository},
      }
    )
  )
  gh = tmp_path / "gh"
  gh.write_text(
    "#!/bin/sh\n"
    'cd "$PREVIEW_FIXTURES" || exit 1\n'
    'case "$*" in\n'
    '  *"/commits/$HEAD_SHA/check-runs?per_page=100")\n'
    "    if [ -f forbidden ]; then echo 'gh: HTTP 403' >&2; exit 17; fi\n"
    "    if [ -f waited ] && [ -f recovered.json ]; then\n"
    "      cat recovered.json\n"
    "    else\n"
    "      cat checks.json\n"
    "    fi ;;\n"
    '  *"/pulls/123")\n'
    "    if [ -f waited ] && [ -f updated-pull.json ]; then\n"
    "      cat updated-pull.json\n"
    "    else\n"
    "      cat pull.json\n"
    "    fi ;;\n"
    "  *) exit 89 ;;\n"
    "esac\n"
  )
  gh.chmod(0o700)
  sleep = tmp_path / "sleep"
  sleep.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$PREVIEW_FIXTURES/waited"\n')
  sleep.chmod(0o700)
  return {
    **os.environ,
    "PATH": f"{tmp_path}:{os.environ['PATH']}",
    "PREVIEW_FIXTURES": str(tmp_path),
    "PREVIEW_MODE": "core",
    "GH_TOKEN": "fixture-only",
    "GITHUB_REPOSITORY": repository["full_name"],
    "GITHUB_OUTPUT": str(tmp_path / "output"),
    "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    "HEAD_SHA": head,
    "PR_NUMBER": "123",
  }


def test_preview_stops_waiting_after_a_new_commit(tmp_path, preview_checks):
  pull = json.loads((tmp_path / "pull.json").read_text())
  pull["head"]["sha"] = "b" * 40
  (tmp_path / "updated-pull.json").write_text(json.dumps(pull))
  (tmp_path / "checks.json").write_text(json.dumps({"check_runs": []}))

  outcome = _run("github_delivery.sh", "preview", preview_checks)

  assert outcome.returncode == 0, outcome.stderr
  assert (tmp_path / "waited").read_text().splitlines() == ["5"]
  assert (tmp_path / "output").read_text() == "selected=false\n"


def _preview_check(check_id, name, conclusion):
  return {
    "id": check_id,
    "name": name,
    "app": {"slug": "github-actions"},
    "status": "completed" if conclusion else "in_progress",
    "conclusion": conclusion,
    "html_url": f"https://github.com/InKCre/impl-py/actions/runs/42/job/{check_id}",
  }


def test_preview_skips_failed_checks_and_accepts_a_rerun_on_the_same_head(
  tmp_path, preview_checks
):
  failed = _preview_check(4, "impl-py checks", "failure")
  timed_out = _preview_check(5, "impl-py e2e tests", "timed_out")
  external = _preview_check(6, "impl-py checks", "success")
  external["app"]["slug"] = "other-ci"
  checks = [
    _preview_check(1, "impl-py checks", "success"),
    _preview_check(3, "Provision isolated branch", "success"),
    failed,
    timed_out,
    external,
  ]
  snapshot = tmp_path / "checks.json"
  snapshot.write_text(json.dumps({"check_runs": checks}))
  output = tmp_path / "output"
  waited = tmp_path / "waited"

  outcome = _run("github_delivery.sh", "preview", preview_checks)

  assert outcome.returncode == 0, outcome.stderr
  assert not waited.exists()
  assert output.read_text() == "selected=false\n"
  summary = (tmp_path / "summary").read_text()
  assert f"[impl-py checks]({failed['html_url']})" in summary
  assert "`failure`" in summary
  assert f"[impl-py e2e tests]({timed_out['html_url']})" in summary
  assert "`timed_out`" in summary
  assert "Re-run all jobs" in summary

  # The GitHub re-run keeps the candidate SHA and sees the latest check attempts.
  output.unlink()
  checks.append(_preview_check(7, "impl-py e2e tests", "success"))
  snapshot.write_text(
    json.dumps({"check_runs": [*checks, _preview_check(8, "impl-py checks", None)]})
  )
  (tmp_path / "recovered.json").write_text(
    json.dumps({"check_runs": [*checks, _preview_check(8, "impl-py checks", "success")]})
  )

  outcome = _run("github_delivery.sh", "preview", preview_checks)

  assert outcome.returncode == 0, outcome.stderr
  assert waited.read_text().splitlines() == ["5"]
  assert output.read_text() == "selected=true\n"


def test_preview_times_out_when_required_checks_never_finish(tmp_path, preview_checks):
  (tmp_path / "checks.json").write_text(
    json.dumps({"check_runs": [_preview_check(1, "impl-py checks", None)]})
  )

  outcome = _run("github_delivery.sh", "preview", preview_checks)

  assert outcome.returncode == 1
  assert (
    f"Timed out waiting for required checks for {preview_checks['HEAD_SHA']}"
    in outcome.stderr
  )
  assert (tmp_path / "waited").read_text().splitlines() == ["5"] * 120
  assert not (tmp_path / "output").exists()
  assert not (tmp_path / "summary").exists()


def test_preview_reports_check_api_permission_errors(tmp_path, preview_checks):
  (tmp_path / "forbidden").touch()

  outcome = _run("github_delivery.sh", "preview", preview_checks)

  assert outcome.returncode == 17
  assert "gh: HTTP 403" in outcome.stderr
  assert not (tmp_path / "waited").exists()
  assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("mode", ["core", "full"])
def test_heroku_preview_only_contacts_requested_apps(tmp_path, mode):
  commands = tmp_path / "calls"
  provider = tmp_path / "provider"
  provider.write_text("""#!/bin/bash
echo "${0##*/} $*" >> "$CALLS"
case "$1" in
  apps:info) echo '{"app":{"stack":{"name":"container"},
                       "region":{"name":"us"},"web_url":"https://fixture.invalid/"}}' ;;
  pipelines:info) echo '{"apps":[]}' ;;
  releases) echo '[{"version":1,"status":"succeeded","description":"Deployed web"}]' ;;
  login) cat >/dev/null ;;
esac
exit 0
""")
  provider.chmod(0o700)
  for binary in ("heroku", "docker", "curl", "pdm"):
    (tmp_path / binary).symlink_to(provider)
  output = tmp_path / "output"
  env = {
    **os.environ,
    "PATH": f"{tmp_path}:{os.environ['PATH']}",
    "CALLS": str(commands),
    "GITHUB_OUTPUT": str(output),
    "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    "PREVIEW_MODE": mode,
    "PR_NUMBER": "123",
    "HEAD_SHA": "a" * 40,
    "HEROKU_API_KEY": "fixture",
    "JWT_SECRET": "fixture",
    "DATABASE_URL": "fixture",
    "EXTENSION_REGISTRY_URL": "fixture",
    "POSTGREST_DATABASE_URL": "fixture",
  }
  result = _run("preview_delivery.sh", "resolve-apps", env)
  assert result.returncode == 0, result.stderr
  env.update(
    {
      key.upper(): v
      for key, v in (line.split("=", 1) for line in output.read_text().splitlines())
    }
  )
  for stage in ("release", "probe", "summarize"):
    result = _run("preview_delivery.sh", stage, env)
    assert result.returncode == 0, result.stderr
  calls = commands.read_text()
  assert "ps:scale web=1:eco --app inkcre-core-py-pr-123" in calls
  assert "https://fixture.invalid/readyz" in calls
  assert ("inkcre-postgrest-pr-123" in calls) == (mode == "full")
  assert ("verify_postgrest_contract.py" in calls) == (mode == "full")
  assert ("PostgREST JWT" in (tmp_path / "summary").read_text()) == (mode == "full")
