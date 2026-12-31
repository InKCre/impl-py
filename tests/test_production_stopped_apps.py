"""Do not migrate an existing self-host database while its web processes are running."""

from pathlib import Path

from tests.delivery.command_stubs import run_script, stub


def _run(directory: Path, active_app: str = ""):
  stub(
    directory / "heroku",
    """
    #!/usr/bin/env python3
    import json, os, sys
    args = sys.argv[1:]
    app = args[args.index("--app") + 1]
    if args[0] == "apps:info":
      print(json.dumps({"app": {"name": app}}))
    elif args[0] == "ps":
      dynos = [{"type": "web", "state": "up"}] if app == os.environ["ACTIVE_APP"] else []
      print(json.dumps(dynos))
    else:
      raise SystemExit("unexpected Heroku mutation or command")
  """,
  )
  return run_script(
    directory,
    "production_delivery.sh",
    "require-stopped-apps",
    env={
      "HEROKU_API_KEY": "test-only",
      "ACTIVE_APP": active_app,
      "APP_NAME": "inkcre-owner-core",
      "POSTGREST_APP_NAME": "inkcre-owner-postgrest",
    },
  )


def test_existing_self_host_apps_must_be_stopped_before_migration(tmp_path: Path) -> None:
  result = _run(tmp_path, active_app="inkcre-owner-postgrest")

  assert result.returncode != 0
  assert "still has dynos" in result.stderr


def test_empty_self_host_formations_are_ready_for_explicit_database_change(
  tmp_path: Path,
) -> None:
  result = _run(tmp_path)

  assert result.returncode == 0, result.stderr
