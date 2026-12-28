from dataclasses import dataclass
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


class WheelPlanError(ExtensionAcquisitionError):
  """The installer rejected a batch before modifying the environment."""


class WheelInstallError(ExtensionAcquisitionError):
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


def _pip(
  *args: str, failure: type[ExtensionAcquisitionError] = WheelPlanError
) -> subprocess.CompletedProcess[str]:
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
  result = subprocess.run(  # noqa: S603 -- arguments are built locally without a shell
    [sys.executable, "-m", "pip", *args],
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
    encoding="utf-8",
    errors="replace",
    check=False,
  )
  if result.returncode:
    raise failure(_safe_pip_failure(result))
  return result


def _safe_pip_failure(result: subprocess.CompletedProcess[str]) -> str:
  stderr = result.stderr.lower()
  for markers, reason in (
    (("resolutionimpossible", "conflicting dependencies"), "dependency conflict"),
    (("no matching distribution", "could not find a version"), "no compatible wheel"),
    (("invalid wheel", "not a supported wheel"), "invalid or unsupported wheel"),
    (("record_text.splitlines",), "missing wheel RECORD"),
    (("hashes", "hash mismatch"), "artifact hash mismatch"),
    (("401 client error", "403 client error"), "repository access denied"),
    (("timed out", "connection error"), "repository connection failed"),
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


def constraints_for(
  directory: Path, versions: dict[str, str], projects: typing.AbstractSet[str]
) -> tuple[Path, set[str]]:
  protected = versions.keys() - projects
  path = directory / "constraints.txt"
  path.write_text(
    "".join(f"{name}==={versions[name]}\n" for name in sorted(protected)), encoding="utf-8"
  )
  return path, protected


@dataclass(frozen=True)
class WheelPlan:
  arguments: tuple[str, ...]
  projects: set[str]

  def install(self) -> subprocess.CompletedProcess[str]:
    if not self.arguments:
      return subprocess.CompletedProcess((), 0)
    before = _wheel_metadata_paths()
    try:
      return _pip("install", "--no-compile", *self.arguments, failure=WheelInstallError)
    except WheelInstallError:
      _discard_incomplete_wheel_metadata(before, self.projects)
      raise


def plan_wheels(
  wheels: tuple[Path, ...], constraints: Path, protected: set[str], *, online: bool = False
) -> WheelPlan:
  """Resolve against this Peer before pausing service or writing distributions."""
  inputs = ("--constraint", str(constraints), *map(str, wheels))
  binary_only = () if online else ("--only-binary=:all:",)
  plan = _pip("install", "--dry-run", "--quiet", "--report", "-", *binary_only, *inputs)

  try:
    requirements = []
    remote = []
    directory = constraints.parent / "dependencies"
    entries = _InstallPlan.model_validate_json(plan.stdout).install
    projects: set[str] = {
      canonicalize_name(item.project, validate=True) for item in entries
    }
    if overlap := projects & protected:
      raise WheelPlanError(f"pip planned to replace protected package {min(overlap)}")
    # Online SDK installation also accepts normal source dependencies. Leave their
    # build to pip under the same constraints. Cold restore accepts wheels only.
    if online and any(not urlsplit(item.url).path.endswith(".whl") for item in entries):
      return WheelPlan(inputs, projects)
    for wheel in entries:
      project = canonicalize_name(wheel.project)
      if re.search(r"[\\\s\x00-\x1f]", wheel.url):
        raise ValueError
      parsed = urlsplit(wheel.url)
      filename = unquote(parsed.path.rsplit("/", 1)[-1])
      if "/" in filename or "\\" in filename:
        raise ValueError
      wheel_project, _, _, _ = parse_wheel_filename(filename)
      if parsed.scheme not in {"file", "http", "https"} or wheel_project != project:
        raise ValueError
      digest = wheel.digest
      if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise WheelPlanError(f"pip plan is missing a valid wheel SHA-256 for {project}")
      url = parsed._replace(fragment="").geturl()
      if parsed.scheme != "file":
        remote.append(f"{project} @ {url} --hash=sha256:{digest}\n")
        url = (directory / filename).as_uri()
      requirements.append(f"{project} @ {url} --hash=sha256:{digest}\n")
  except ValueError:
    raise WheelPlanError("pip did not produce a usable wheel installation plan") from None

  if not requirements:
    return WheelPlan((), projects)
  path = constraints.with_name("install-wheels.txt")
  args = (
    "--only-binary=:all:",
    "--no-deps",
    "--require-hashes",
    "--requirement",
    str(path),
  )
  if remote:
    # Resolve private-index credentials while staging. The install itself is offline.
    path.write_text("".join(remote), encoding="utf-8")
    _pip("download", "--dest", str(directory), *args)
  path.write_text("".join(requirements), encoding="utf-8")
  return WheelPlan(("--no-index", *args), projects)


class PeerPip(PipDistributionConsumer):
  """Let the SDK verify the exact release on both sides of an online installation."""

  def __init__(self, origin: str):
    super().__init__(origin, runner=lambda args: _pip(*args))

  def prepare(
    self, wheel: Path, project: str, versions: dict[str, str]
  ) -> PipDistributionConsumer:
    name = canonicalize_name(project)
    constraints = constraints_for(wheel.parent, versions, {name})
    plan = plan_wheels((wheel,), *constraints, online=True)
    if name not in plan.projects:
      raise WheelPlanError(f"pip did not select the expected wheel for {name}")

    def install(arguments: list[str]) -> subprocess.CompletedProcess[str]:
      if arguments[0] != "install" or str(wheel) not in arguments:
        raise ExtensionAcquisitionError("Install differs from selected wheel")
      return plan.install()

    return PipDistributionConsumer(self.origin, runner=install)


__all__ = [
  "AcquiredDistribution",
  "DistributionConsumer",
  "DistributionModules",
  "PipDistributionConsumer",
]
