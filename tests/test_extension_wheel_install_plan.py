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
  def run(*entries, write=None, conflict=b""):
    calls = []

    def pip(*args):
      calls.append(args)
      if len(calls) == 1:
        assert {"--dry-run", "--quiet", str(extension)} <= set(args)
        assert args[args.index("--report") + 1] == "-"
        plan = json.dumps({"version": "1", "install": entries}).encode()
        return CompletedProcess(args, int(bool(conflict)), plan, conflict)
      assert write is not None and len(calls) == 2
      assert {"--no-deps", "--no-index", "--require-hashes"} <= set(args)
      requirements = Path(args[args.index("--requirement") + 1])
      failure = write(requirements.read_text().splitlines()) or b""
      return CompletedProcess(args, int(bool(failure)), b"", failure)

    monkeypatch.setattr(distribution, "_pip_startup_install", pip)
    distribution.apply_startup_wheels((extension,), tmp_path / "constraints", {"core-dep"})
    assert len(calls) == 2

  return run


@pytest.mark.parametrize("version", ["1.0+other", "1.0"])
def test_startup_rejects_protected_replacements_before_install(install, version):
  url = f"https://repo.invalid/Core_Dep-{version}-py3-none-any.whl"
  with pytest.raises(
    distribution.StartupWheelPlanError, match="protected package core-dep"
  ):
    install(wheel("Core_Dep", version, url))


def test_startup_replays_only_approved_wheels_without_resolving_again(install, extension):
  dep_url = "https://repo.invalid/new_dep-2.0-py3-none-any.whl"

  def check(requirements):
    assert requirements == [
      f"my-ext @ {extension.as_uri()} --hash=sha256:{SHA256}",
      f"new-dep @ {dep_url} --hash=sha256:{SHA256}",
    ]

  install(
    wheel("my-ext", "1.0", extension.as_uri()),
    wheel("new-dep", "2.0", dep_url + "#sha256=" + "b" * 64),
    write=check,
  )


def test_startup_summarizes_pip_stderr_without_echoing_credentials(install):
  with pytest.raises(distribution.StartupWheelPlanError) as error:
    install(conflict=b"ERROR: ResolutionImpossible: https://user:secret@repo.invalid")
  assert str(error.value) == "pip exited with status 1 (dependency conflict)"


@pytest.mark.parametrize(
  "archive", [None, {"hashes": {"sha256": None}}, {"hashes": {"sha256": "invalid"}}]
)
def test_install_rejects_report_without_valid_sha256(install, extension, archive):
  with pytest.raises(distribution.StartupWheelPlanError, match="valid wheel SHA-256"):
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
    return b"record_text.splitlines"

  with pytest.raises(distribution.StartupWheelInstallError, match="missing wheel RECORD"):
    install(
      wheel("my-ext", "1.0", extension.as_uri()),
      wheel("some-dep", "2.0", "https://repo.invalid/some_dep-2.0-py3-none-any.whl"),
      write=write,
    )
  assert not fresh.exists()
  assert all(path.is_dir() for path in (complete, unrelated, old))
