import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from app.business.extension import distribution


SHA256 = "a" * 64


def wheel(project: str, version: str, url: str, **download):
  return {
    "metadata": {"name": project, "version": version},
    "download_info": {
      "url": url,
      "archive_info": {"hashes": {"sha256": SHA256}},
      **download,
    },
  }


@pytest.fixture
def extension(tmp_path):
  return tmp_path / "my_ext-1.0-py3-none-any.whl"


@pytest.fixture
def install(monkeypatch, tmp_path, extension):
  def run(*entries, write=None, download=None, online=False):
    calls = []

    def pip(command, *, env, **_):
      args = command[3:]
      assert "PIP_TARGET" not in env
      calls.append(args)
      if len(calls) == 1:
        assert {"--dry-run", "--quiet", str(extension)} <= set(args)
        assert args[args.index("--report") + 1] == "-"
        plan = json.dumps({"version": "1", "install": entries})
        return CompletedProcess(args, 0, plan, "")
      assert {"--no-deps", "--require-hashes"} <= set(args)
      lines = Path(args[args.index("--requirement") + 1]).read_text().splitlines()
      if args[0] == "download":
        assert download is not None and "--no-index" not in args
        failure = download(lines, Path(args[args.index("--dest") + 1]))
      else:
        assert args[0] == "install" and "--no-index" in args
        assert write is not None
        failure = write(lines)
      return CompletedProcess(args, int(bool(failure)), "", failure)

    monkeypatch.setenv("PIP_TARGET", str(tmp_path / "ignored"))
    monkeypatch.setattr(distribution.subprocess, "run", pip)
    plan = distribution.plan_wheels(
      (extension,), tmp_path / "constraints", {"core-dep"}, online=online
    )
    plan.install()
    assert len(calls) == 2 + int(download is not None)

  return run


@pytest.mark.parametrize("version", ["1.0+other", "1.0"])
def test_startup_rejects_protected_replacements_before_install(install, version):
  url = f"https://repo.invalid/Core_Dep-{version}-py3-none-any.whl"
  with pytest.raises(distribution.WheelPlanError, match="protected package core-dep"):
    install(wheel("Core_Dep", version, url))


@pytest.mark.parametrize("online", [True, False])
def test_install_uses_only_the_approved_local_wheels(install, extension, online):
  filename = "new_dep-2.0-py3-none-any.whl"
  dep_url = "https://repo.invalid/" + filename
  local = []

  def stage(lines, directory):
    assert lines == [f"new-dep @ {dep_url} --hash=sha256:{SHA256}"]
    directory.mkdir(exist_ok=True)
    target = directory / filename
    target.touch()
    local.append(target.as_uri())

  def check(requirements):
    assert requirements == [
      f"my-ext @ {extension.as_uri()} --hash=sha256:{SHA256}",
      f"new-dep @ {local[0]} --hash=sha256:{SHA256}",
    ]

  install(
    wheel("my-ext", "1.0", extension.as_uri()),
    wheel("new-dep", "2.0", dep_url + "#sha256=" + "b" * 64),
    write=check,
    download=stage,
    online=online,
  )


@pytest.mark.parametrize(
  "archive", [None, {"hashes": {"sha256": None}}, {"hashes": {"sha256": "invalid"}}]
)
def test_install_rejects_report_without_valid_sha256(install, extension, archive):
  with pytest.raises(distribution.WheelPlanError, match="valid wheel SHA-256"):
    install(wheel("my-ext", "1.0", extension.as_uri(), archive_info=archive))


def test_failed_install_removes_only_new_incomplete_metadata(
  monkeypatch, tmp_path, install, extension
):
  fresh = tmp_path / "my_ext-1.0.dist-info"
  complete = tmp_path / "some_dep-2.0.dist-info"
  old = tmp_path / "my_ext-0.9.dist-info"
  unrelated = tmp_path / "other-1.0.dist-info"
  old.mkdir()
  monkeypatch.setattr(distribution.sysconfig, "get_path", lambda scheme: str(tmp_path))

  def write(_requirements):
    fresh.mkdir()
    complete.mkdir()
    unrelated.mkdir()
    (complete / "RECORD").touch()
    return "record_text.splitlines"

  with pytest.raises(distribution.WheelInstallError, match="missing wheel RECORD"):
    install(
      wheel("my-ext", "1.0", extension.as_uri()),
      wheel("some-dep", "2.0", (tmp_path / "some_dep-2.0-py3-none-any.whl").as_uri()),
      write=write,
    )
  assert not fresh.exists()
  assert all(path.is_dir() for path in (complete, unrelated, old))
