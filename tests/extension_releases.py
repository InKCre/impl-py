"""Registry records and their exact local wheel metadata for host tests."""

from importlib.metadata import EntryPoint
from unittest.mock import Mock

from inkcre_extension_runtime_core_py.generated.registry import (
  Distribution,
  NativeReleaseRecord,
  State,
)
from inkcre_extension_runtime_core_py.contracts import InstalledExtensionRecord

from app.business.extension.distribution import AcquiredDistribution
from app.business.extension.errors import ExtensionRegistryError


def release(name: str, version: str) -> NativeReleaseRecord:
  leaf = name.rsplit("/", 1)[-1].replace("-", "_")
  project = f"inkcre-ext-{leaf.replace('_', '-')}"
  module = f"inkcre_ext_{leaf}"
  return NativeReleaseRecord(
    name=name,
    nickname=leaf.title(),
    version=version,
    state=State.published,
    distribution=Distribution.python,
    python={
      "project": project,
      "host_sdk": "core-py",
      "host_sdk_version": ">=0.2.0 <0.4.0",
      "entry_point": {
        "group": "inkcre.core.extensions",
        "name": leaf,
        "object": f"{module}:{leaf.title()}",
      },
      "simple_url": f"https://registry.example/simple/{project}/",
    },
  )


class ReleaseReader:
  def __init__(self, *releases: NativeReleaseRecord) -> None:
    self.releases = {(r.name, r.version): r for r in releases}
    self.lookups: list[tuple[str, str]] = []

  def get(self, name: str, version: str) -> NativeReleaseRecord:
    self.lookups.append((name, version))
    if (name, version) not in self.releases:
      raise ExtensionRegistryError(f"Registry unavailable for {name}@{version}")
    return self.releases[name, version]


def acquired_distribution(descriptor: NativeReleaseRecord) -> AcquiredDistribution:
  assert descriptor.python is not None
  record = InstalledExtensionRecord.model_validate(
    {
      "schema_version": 1,
      "name": descriptor.name,
      "version": descriptor.version,
      "host_sdk": {"name": "core-py", "version": descriptor.python.host_sdk_version},
      "python": {
        "project": descriptor.python.project,
        "project_version": descriptor.version,
        "entry_point": descriptor.python.entry_point.model_dump(),
      },
    }
  )
  entry = descriptor.python.entry_point
  return AcquiredDistribution(
    Mock(), record, EntryPoint(entry.name, entry.object, entry.group)
  )
