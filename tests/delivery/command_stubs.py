"""Run checked-in delivery scripts against temporary provider commands."""

from pathlib import Path
import os
import subprocess
from textwrap import dedent


AUTOMATION = Path(__file__).resolve().parents[2] / "scripts/automation"


def stub(path: Path, program: str) -> None:
  path.write_text(dedent(program).lstrip(), encoding="utf-8")
  path.chmod(0o700)


def isolated_env(directory: Path) -> dict[str, str]:
  """Use local provider commands and keep credentials and Git overrides outside."""
  return {
    "HOME": str(directory),
    "TMPDIR": str(directory),
    "PATH": f"{directory}:{os.environ['PATH']}",
    "GIT_CONFIG_NOSYSTEM": "1",
  }


def run_script(
  directory: Path,
  script: str,
  *args: str,
  cwd: Path | None = None,
  timeout: float | None = None,
  env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
  return subprocess.run(  # noqa: S603 - repository scripts with local provider stubs
    ["bash", str(AUTOMATION / script), *args],
    cwd=cwd,
    timeout=timeout,
    env=isolated_env(directory) | env,
    check=False,
    capture_output=True,
    text=True,
  )
