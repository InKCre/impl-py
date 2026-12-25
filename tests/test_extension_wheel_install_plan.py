import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from app.business.extension import distribution


def wheel(project: str, version: str, url: str):
  return {
    "metadata": {"name": project, "version": version},
    "download_info": {"url": url},
  }


@pytest.mark.parametrize("version", ["1.0+other", "1.0"])
def test_startup_rejects_protected_replacements_before_install(
  monkeypatch, tmp_path, version
):
  calls = []

  def pip(*args):
    calls.append(args)
    assert "--dry-run" in args
    payload = {
      "version": "1",
      "install": [
        wheel(
          "Core_Dep", version, f"https://repo.invalid/Core_Dep-{version}-py3-none-any.whl"
        )
      ],
    }
    Path(args[args.index("--report") + 1]).write_text(json.dumps(payload))
    return CompletedProcess(args, 0, b"", b"")

  monkeypatch.setattr(distribution, "_pip_startup_install", pip)
  with pytest.raises(
    distribution.StartupWheelPlanError, match="protected package core-dep"
  ):
    distribution.apply_startup_wheels(
      (tmp_path / "my_ext-1.0-py3-none-any.whl",), tmp_path / "constraints", {"core-dep"}
    )
  assert len(calls) == 1


def test_startup_replays_only_approved_wheels_without_resolving_again(
  monkeypatch, tmp_path
):
  extension = tmp_path / "my_ext-1.0-py3-none-any.whl"
  dep_url = "https://repo.invalid/new_dep-2.0-py3-none-any.whl"
  calls = []

  def pip(*args):
    calls.append(args)
    if "--dry-run" in args:
      payload = {
        "version": "1",
        "install": [
          wheel("my-ext", "1.0", extension.as_uri()),
          wheel("new-dep", "2.0", dep_url),
        ],
      }
      Path(args[args.index("--report") + 1]).write_text(json.dumps(payload))
    else:
      assert "--no-deps" in args
      assert "--no-index" in args
      requirements = Path(args[args.index("--requirement") + 1]).read_text()
      assert requirements.splitlines() == [
        f"my-ext @ {extension.as_uri()}",
        f"new-dep @ {dep_url}",
      ]
    return CompletedProcess(args, 0, b"", b"")

  monkeypatch.setattr(distribution, "_pip_startup_install", pip)
  distribution.apply_startup_wheels((extension,), tmp_path / "constraints", {"core-dep"})
  assert len(calls) == 2


def test_startup_summarizes_pip_stderr_without_echoing_credentials(monkeypatch, tmp_path):
  def pip(*args):
    assert "--dry-run" in args
    return CompletedProcess(
      args, 1, b"", b"ERROR: ResolutionImpossible: https://user:secret@repo.invalid"
    )

  monkeypatch.setattr(distribution, "_pip_startup_install", pip)
  with pytest.raises(distribution.StartupWheelPlanError) as error:
    distribution.apply_startup_wheels(
      (tmp_path / "extension.whl",), tmp_path / "constraints", {"core-dep"}
    )
  assert str(error.value) == "pip exited with status 1 (dependency conflict)"
