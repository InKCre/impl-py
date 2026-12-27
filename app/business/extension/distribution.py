from functools import cache, cached_property
import importlib.metadata as metadata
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
from pydantic import AliasPath, BaseModel, Field

from inkcre_extension_runtime_core_py.distribution import (
  AcquiredDistribution,
  PipDistributionConsumer,
)
from inkcre_extension_runtime_core_py.modules import DistributionModules

from .errors import ExtensionAcquisitionError
from .release import ExtensionReleaseDescriptor, PythonReleaseDescriptor


class InstalledPackage(metadata.Distribution):
  """Memoize metadata for one environment inspection, including missing records."""

  def __init__(self, package: metadata.Distribution) -> None:
    self._source = package
    self._read = cache(package.read_text)

  def read_text(self, filename: str) -> str | None:
    return self._read(filename)

  def locate_file(self, path: str | os.PathLike[str]) -> metadata.SimplePath:
    return self._source.locate_file(path)

  @cached_property
  def metadata(self) -> metadata.PackageMetadata:
    return self._source.metadata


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
      "PYTHONIOENCODING": "utf-8",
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


class _Wheel(BaseModel):
  project: str = Field(validation_alias=AliasPath("metadata", "name"))
  url: str = Field(validation_alias=AliasPath("download_info", "url"))
  digest: object = Field(
    default=None,
    validation_alias=AliasPath("download_info", "archive_info", "hashes", "sha256"),
  )


class _InstallPlan(BaseModel):
  version: typing.Literal["1"]
  install: list[_Wheel]


def apply_startup_wheels(
  wheels: tuple[Path, ...], constraints: Path, protected: set[str]
) -> None:
  """Resolve once, then install only the validated wheel artifacts."""
  plan = _pip_startup_install(
    "--dry-run",
    "--quiet",
    "--report",
    "-",
    "--constraint",
    str(constraints),
    *(str(wheel) for wheel in wheels),
  )
  if plan.returncode:
    raise StartupWheelPlanError(_safe_pip_failure(plan))

  try:
    requirements = []
    projects: set[str] = set()
    for wheel in _InstallPlan.model_validate_json(plan.stdout).install:
      project = canonicalize_name(wheel.project, validate=True)
      if project in protected:
        raise StartupWheelPlanError(f"pip planned to replace protected package {project}")
      if re.search(r"[\\\s\x00-\x1f]", wheel.url):
        raise ValueError
      parsed = urlsplit(wheel.url)
      wheel_project, _, _, _ = parse_wheel_filename(unquote(parsed.path.rsplit("/", 1)[-1]))
      if parsed.scheme not in {"file", "http", "https"} or wheel_project != project:
        raise ValueError
      digest = wheel.digest
      if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise StartupWheelPlanError(
          f"pip plan is missing a valid wheel SHA-256 for {project}"
        )
      url = parsed._replace(fragment="").geturl()
      requirements.append(f"{project} @ {url} --hash=sha256:{digest}\n")
      projects.add(project)
  except ValueError:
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
