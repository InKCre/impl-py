from pathlib import Path

import pytest

from tests.delivery.command_stubs import run_script, stub


def _run(directory: Path, **variables: str):
  stub(
    directory / "heroku",
    r"""
    #!/usr/bin/env python3
    import json, os, sys
    from pathlib import Path

    args = sys.argv[1:]
    with Path(os.environ["HEROKU_CALLS"]).open("a") as calls:
      calls.write(" ".join(args) + "\n")
    app = args[args.index("--app") + 1]
    if app == os.environ.get("HEROKU_FAILED_APP"):
      raise SystemExit(1)
    name = app
    if app == "inkcre-core-production":
      name = os.environ.get("HEROKU_UNEXPECTED_NAME", app)
    print(json.dumps({"app": {"name": name, "web_url": f"https://{app}.example/"}}))
  """,
  )
  return run_script(
    directory,
    "production_delivery.sh",
    "resolve-apps",
    env={
      "GITHUB_OUTPUT": str(directory / "github-output.txt"),
      "HEROKU_API_KEY": "test-only",
      "HEROKU_APP_NAME": "inkcre-core-production",
      "POSTGREST_APP_NAME": "inkcre-postgrest-production",
      "HEROKU_CALLS": str(directory / "heroku-calls.txt"),
      "REQUIRE_EXISTING_APPS": "true",
      **variables,
    },
  )


def test_production_app_resolution_reads_exact_existing_app_pair(tmp_path: Path) -> None:
  result = _run(tmp_path)

  assert result.returncode == 0, result.stderr
  calls = (tmp_path / "heroku-calls.txt").read_text(encoding="utf-8")
  assert "apps:info --app inkcre-core-production --json" in calls
  assert "apps:info --app inkcre-postgrest-production --json" in calls
  assert "apps:create" not in calls
  output = (tmp_path / "github-output.txt").read_text(encoding="utf-8")
  assert "core_app_created=false" in output
  assert "postgrest_app_created=false" in output


def test_production_app_resolution_fails_closed_on_auth_or_lookup_error(
  tmp_path: Path,
) -> None:
  result = _run(tmp_path, HEROKU_FAILED_APP="inkcre-core-production")

  assert result.returncode != 0
  assert "Could not read configured production Heroku app" in result.stderr
  calls = (tmp_path / "heroku-calls.txt").read_text(encoding="utf-8")
  assert "apps:create" not in calls


@pytest.mark.parametrize("unexpected_name", ["", "another-app"])
def test_production_app_resolution_rejects_wrong_app_identity(
  tmp_path: Path,
  unexpected_name: str,
) -> None:
  result = _run(tmp_path, HEROKU_UNEXPECTED_NAME=unexpected_name)

  assert result.returncode != 0
  assert "unexpected app identity" in result.stderr
  calls = (tmp_path / "heroku-calls.txt").read_text(encoding="utf-8")
  assert "apps:create" not in calls
