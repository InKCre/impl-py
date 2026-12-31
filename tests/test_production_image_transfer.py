"""Keep exact Heroku image transfers ahead of a maintenance migration."""

import json
from pathlib import Path

from tests.delivery.command_stubs import run_script, stub


HEAD = "a" * 40
CREDENTIAL = "test-heroku-token-must-not-appear"


def _run(directory: Path, command: str, **variables: str):
  stub(
    directory / "docker",
    r"""
    #!/usr/bin/env python3
    import json, os, sys
    from pathlib import Path

    args = sys.argv[1:]
    if args[0] == "login" and "MISMATCH_REMOTE" not in os.environ:
      sys.stdin.read()
      raise SystemExit(0)
    with Path(os.environ["DOCKER_CALLS"]).open("a") as calls:
      calls.write(json.dumps(args) + "\n")
    if args[:2] == ["image", "inspect"]:
      wrong = args[-1] == os.environ.get("MISMATCH_REMOTE")
      print("sha256:wrong-content" if wrong else "sha256:source-content")
    elif args[0] != "pull" and not (
      args[0] in ("tag", "push") and "MISMATCH_REMOTE" not in os.environ
    ):
      raise SystemExit("unexpected Docker command")
  """,
  )
  return run_script(
    directory,
    "production_delivery.sh",
    command,
    env={
      "APP_NAME": "inkcre-owner-core",
      "HEAD_SHA": HEAD,
      "POSTGREST_APP_NAME": "inkcre-owner-postgrest",
      "DOCKER_CALLS": str(directory / "docker-calls.jsonl"),
      **variables,
    },
  )


def test_transfer_images_pushes_only_the_exact_process_tags(tmp_path: Path) -> None:
  result = _run(tmp_path, "transfer-images", HEROKU_API_KEY=CREDENTIAL)
  assert result.returncode == 0, result.stderr
  assert CREDENTIAL not in result.stdout + result.stderr
  calls = [
    json.loads(line) for line in (tmp_path / "docker-calls.jsonl").read_text().splitlines()
  ]
  expected_tags = {
    "registry.heroku.com/inkcre-owner-core/web": f"inkcre-production-web:{HEAD}",
    "registry.heroku.com/inkcre-owner-core/release": f"inkcre-production-release:{HEAD}",
    "registry.heroku.com/inkcre-owner-postgrest/web": f"inkcre-production-postgrest:{HEAD}",
  }
  assert {call[2]: call[1] for call in calls if call[0] == "tag"} == expected_tags
  assert {call[1] for call in calls if call[0] == "push"} == expected_tags.keys()


def test_release_refuses_a_remote_tag_with_different_image_content(tmp_path: Path) -> None:
  result = _run(
    tmp_path,
    "verify-transferred-images",
    MISMATCH_REMOTE="registry.heroku.com/inkcre-owner-core/web",
  )
  assert result.returncode != 0
  assert "does not match source image" in result.stderr
