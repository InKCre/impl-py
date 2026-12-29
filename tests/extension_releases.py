"""Registry records and their exact local wheel metadata for host tests."""

from collections.abc import Mapping
import json
from pathlib import Path
from unittest.mock import AsyncMock

from inkcre_extension_runtime_core_py.generated.registry import (
  Distribution,
  NativeReleaseRecord,
  State,
)
from inkcre_extension_runtime_core_py.contracts import InstalledExtensionRecord

from app.business.extension.distribution import AcquiredDistribution
from app.business.extension.errors import ExtensionRegistryError
from app.version import CORE_VERSION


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
  def __init__(self, monkeypatch, *releases: NativeReleaseRecord) -> None:
    from app.business.extension import main as host

    self.origin = AsyncMock(return_value="https://registry.example")
    monkeypatch.setattr(host, "resolve_extension_registry_origin", self.origin)
    monkeypatch.setattr(
      host.RegistryReleaseClient, "get", lambda _, name, version: self.get(name, version)
    )
    self.releases = {(r.name, r.version): r for r in releases}
    self.lookups: list[tuple[str, str]] = []

  def get(self, name: str, version: str) -> NativeReleaseRecord:
    self.lookups.append((name, version))
    if (name, version) not in self.releases:
      raise ExtensionRegistryError(f"Registry unavailable for {name}@{version}")
    return self.releases[name, version]


def installed_record(descriptor: NativeReleaseRecord) -> InstalledExtensionRecord:
  assert descriptor.python is not None
  return InstalledExtensionRecord.model_validate(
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


def install_release(
  site: Path,
  descriptor: NativeReleaseRecord,
  direct_url: Mapping[str, object] | None = None,
) -> AcquiredDistribution:
  record = installed_record(descriptor)
  project, entry = record.python.project, record.python.entry_point
  folder = site / f"{project.replace('-', '_')}-{record.version}.dist-info"
  folder.mkdir()
  (folder / "inkcre-extension.json").write_text(record.model_dump_json())
  (folder / "METADATA").write_text(f"Name: {project}\nVersion: {record.version}\n")
  (folder / "entry_points.txt").write_text(
    f"[{entry.group}]\n{entry.name} = {entry.object}\n"
  )
  (folder / "RECORD").write_text(f"{folder.name}/METADATA,,\n")
  if direct_url is not None:
    (folder / "direct_url.json").write_text(json.dumps(dict(direct_url)))
  acquired = AcquiredDistribution.discover(record.name, record.version, CORE_VERSION)
  assert acquired is not None
  return acquired
