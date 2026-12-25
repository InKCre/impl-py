import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import typing
from urllib.parse import unquote, urlsplit

from packaging.utils import canonicalize_name, parse_wheel_filename

from inkcre_extension_runtime_core_py.distribution import (
  AcquiredDistribution,
  PipDistributionConsumer,
)
from inkcre_extension_runtime_core_py.modules import DistributionModules

from .errors import ExtensionAcquisitionError
from .release import ExtensionReleaseDescriptor, PythonReleaseDescriptor


class DistributionConsumer(typing.Protocol):
  def download(
    self,
    release: ExtensionReleaseDescriptor,
    association: PythonReleaseDescriptor,
    host_version: str,
    wheel_dir: Path,
  ) -> Path: ...

  def apply(
    self,
    extension_wheel: Path,
    release: ExtensionReleaseDescriptor,
    association: PythonReleaseDescriptor,
    host_version: str,
  ) -> AcquiredDistribution: ...


class StartupWheelPlanError(ExtensionAcquisitionError):
  """The installer rejected a batch before modifying the environment."""


class StartupWheelInstallError(ExtensionAcquisitionError):
  """pip failed during installation and may have left successful writes."""


def _wheel_metadata_paths() -> set[Path]:
  roots = {Path(sysconfig.get_path(scheme)) for scheme in ("purelib", "platlib")}
  return {metadata for root in roots for metadata in root.glob("*.dist-info")}


def _discard_incomplete_wheel_metadata(before: set[Path], projects: set[str]) -> None:
  # A wheel that failed before pip wrote RECORD must not satisfy later resolution.
  # Limit cleanup to new metadata from the approved plan. Complete installs stay.
  for metadata in _wheel_metadata_paths() - before:
    project = canonicalize_name(metadata.stem.rpartition("-")[0])
    if project in projects and not (metadata / "RECORD").is_file():
      shutil.rmtree(metadata)


def _pip_startup_install(*args: str) -> subprocess.CompletedProcess[bytes]:
  # Keep index/transport settings, but discard pip options that can add requirements
  # or alter which environment is resolved or written.
  pip_settings = {
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_NO_INDEX",
    "PIP_FIND_LINKS",
    "PIP_TRUSTED_HOST",
    "PIP_CERT",
    "PIP_CLIENT_CERT",
    "PIP_PROXY",
    "PIP_TIMEOUT",
    "PIP_RETRIES",
    "PIP_CACHE_DIR",
  }
  return subprocess.run(  # noqa: S603 -- arguments are built locally without a shell
    [sys.executable, "-m", "pip", "install", "--only-binary=:all:", *args],
    env={
      **{
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("PIP_") or key in pip_settings
      },
      "PIP_CONFIG_FILE": os.devnull,
      "PIP_DISABLE_PIP_VERSION_CHECK": "1",
      "PIP_NO_INPUT": "1",
      "PYTHONNOUSERSITE": "1",
    },
    capture_output=True,
    check=False,
  )


def _safe_pip_failure(result: subprocess.CompletedProcess[bytes]) -> str:
  stderr = result.stderr.lower()
  for markers, reason in (
    ((b"resolutionimpossible", b"conflicting dependencies"), "dependency conflict"),
    ((b"no matching distribution", b"could not find a version"), "no compatible wheel"),
    ((b"invalid wheel", b"not a supported wheel"), "invalid or unsupported wheel"),
    ((b"record_text.splitlines",), "missing wheel RECORD"),
    ((b"hashes", b"hash mismatch"), "artifact hash mismatch"),
    ((b"401 client error", b"403 client error"), "repository access denied"),
    ((b"timed out", b"connection error"), "repository connection failed"),
  ):
    if any(marker in stderr for marker in markers):
      return f"pip exited with status {result.returncode} ({reason})"
  return f"pip exited with status {result.returncode}"


def apply_startup_wheels(
  wheels: tuple[Path, ...], constraints: Path, protected: set[str]
) -> None:
  """Resolve once, then install only the validated wheel artifacts."""
  report = constraints.with_name("startup-install-report.json")
  report.unlink(missing_ok=True)
  plan = _pip_startup_install(
    "--dry-run",
    "--report",
    str(report),
    "--constraint",
    str(constraints),
    *(str(wheel) for wheel in wheels),
  )
  if plan.returncode:
    raise StartupWheelPlanError(_safe_pip_failure(plan))

  try:
    payload = json.loads(report.read_text(encoding="utf-8"))
    entries = payload["install"]
    if payload["version"] != "1" or not isinstance(entries, list):
      raise ValueError
    requirements = []
    projects: set[str] = set()
    for entry in entries:
      project = canonicalize_name(entry["metadata"]["name"], validate=True)
      if project in protected:
        raise StartupWheelPlanError(f"pip planned to replace protected package {project}")
      download = entry["download_info"]
      url = download["url"]
      if (
        not isinstance(url, str)
        or "\\" in url
        or any(character.isspace() or ord(character) < 32 for character in url)
      ):
        raise ValueError
      parsed = urlsplit(url)
      wheel_project, _, _, _ = parse_wheel_filename(unquote(parsed.path.rsplit("/", 1)[-1]))
      if parsed.scheme not in {"file", "http", "https"} or wheel_project != project:
        raise ValueError
      digest = download.get("archive_info", {}).get("hashes", {}).get("sha256")
      if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise StartupWheelPlanError(
          f"pip plan is missing a valid wheel SHA-256 for {project}"
        )
      url = parsed._replace(fragment="").geturl()
      requirements.append(f"{project} @ {url} --hash=sha256:{digest}\n")
      projects.add(project)
  except (KeyError, TypeError, ValueError, OSError):
    raise StartupWheelPlanError(
      "pip did not produce a usable wheel installation plan"
    ) from None

  if requirements:
    requirements_path = constraints.with_name("startup-install-wheels.txt")
    requirements_path.write_text("".join(requirements), encoding="utf-8")
    # Replaying only the approved URLs without dependency resolution prevents a
    # second resolver run from substituting a protected distribution.
    before = _wheel_metadata_paths()
    result = _pip_startup_install(
      "--no-compile",
      "--no-index",
      "--no-deps",
      "--require-hashes",
      "--requirement",
      str(requirements_path),
    )
    if result.returncode:
      _discard_incomplete_wheel_metadata(before, projects)
      raise StartupWheelInstallError(_safe_pip_failure(result))


__all__ = [
  "AcquiredDistribution",
  "DistributionConsumer",
  "DistributionModules",
  "PipDistributionConsumer",
]
