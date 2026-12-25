import os
from pathlib import Path
import subprocess
import sys
import typing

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


def apply_startup_wheels(wheels: tuple[Path, ...], constraints: Path) -> None:
  """Resolve all staged wheels together, before any extension can be imported."""
  result = subprocess.run(  # noqa: S603 -- arguments are constructed locally, without a shell
    [
      sys.executable,
      "-m",
      "pip",
      "install",
      "--no-compile",
      "--constraint",
      str(constraints),
      *(str(wheel) for wheel in wheels),
    ],
    env={
      **os.environ,
      "PIP_CONFIG_FILE": os.devnull,
      "PIP_DISABLE_PIP_VERSION_CHECK": "1",
      "PIP_NO_INPUT": "1",
      "PYTHONNOUSERSITE": "1",
    },
    capture_output=True,
    check=False,
  )
  if result.returncode:
    projects = ", ".join(wheel.name for wheel in wheels)
    raise ExtensionAcquisitionError(
      f"pip startup installation exited with status {result.returncode}: {projects}"
    )


__all__ = [
  "AcquiredDistribution",
  "DistributionConsumer",
  "DistributionModules",
  "PipDistributionConsumer",
]
