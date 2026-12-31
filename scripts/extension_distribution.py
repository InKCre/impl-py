from __future__ import annotations

import argparse
import ast
import configparser
from email.parser import BytesParser
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import tomllib
from typing import Annotated, Literal
import zipfile

from inkcre_extension_toolkit.contracts import (
  CanonicalExtensionName,
  ContractModel,
  NativePrepareReleaseRequest,
  StrictSemVer,
  validate_host_sdk_range,
)
from inkcre_extension_toolkit.python_distribution import inspect_wheel
from packaging.requirements import Requirement
from pydantic import AfterValidator, BaseModel, Field
from semantic_version import NpmSpec, Version as SDKVersion


ENTRY_POINT_GROUP = "inkcre.core.extensions"


NonEmpty = Annotated[str, Field(min_length=1)]


class EntryPoint(BaseModel):
  group: str = ENTRY_POINT_GROUP
  name: NonEmpty
  object: NonEmpty


class ProducerProject(ContractModel):
  coordinate: CanonicalExtensionName
  nickname: Annotated[str, Field(min_length=1, max_length=128)]
  version: StrictSemVer
  project: NonEmpty
  host_sdk: Literal["core-py"]
  host_sdk_version: Annotated[
    str, Field(min_length=1), AfterValidator(validate_host_sdk_range)
  ]
  entry_point: EntryPoint
  dependencies: tuple[str, ...]

  def prepare_document(
    self, *, source_repository: str, source_revision: str, build_id: str
  ) -> dict[str, object]:
    return NativePrepareReleaseRequest.model_validate(
      {
        "nickname": self.nickname,
        "version": self.version,
        "python": {
          **self.model_dump(
            include={"project", "host_sdk", "host_sdk_version", "entry_point"}
          ),
          "source_repository": source_repository,
          "source_revision": source_revision,
          "build_id": build_id,
        },
      }
    ).model_dump(mode="json", exclude_none=True)


class CaseSensitiveConfigParser(configparser.ConfigParser):
  def optionxform(self, optionstr: str) -> str:
    return optionstr


def read_project(project_directory: Path) -> ProducerProject:
  pyproject = project_directory / "pyproject.toml"
  value = tomllib.loads(pyproject.read_text(encoding="utf-8"))
  try:
    project = value["project"]
    producer = value["tool"]["inkcre-extension"]
    entries = project["entry-points"][ENTRY_POINT_GROUP]
    if not isinstance(entries, dict) or len(entries) != 1:
      raise ValueError("expected exactly one Core Extension entry point")
    name, target = next(iter(entries.items()))
    return ProducerProject(
      coordinate=producer["name"],
      nickname=producer["nickname"],
      version=project["version"],
      project=project["name"],
      host_sdk=producer["host-sdk"],
      host_sdk_version=producer["host-sdk-version"],
      entry_point=EntryPoint(name=name, object=target),
      dependencies=project.get("dependencies", ()),
    )
  except (KeyError, TypeError, ValueError) as error:
    raise ValueError(f"Invalid Extension metadata in {pyproject}: {error}") from error


def verify_wheel(project: ProducerProject, wheel_path: Path) -> ast.ClassDef:
  """Check the artifact and expose its entry class without importing the package."""
  content = wheel_path.read_bytes()
  entry = project.entry_point
  wheel = inspect_wheel(
    wheel_path.name,
    content,
    expected_project=project.project,
    expected_release_version=project.version,
    expected_entry_point=entry,
  )
  # The Registry checks the declared entry. A first-party package must have
  # only that entry, in the shared namespace, with the matching runtime ID.
  with zipfile.ZipFile(BytesIO(content)) as archive:
    names = archive.namelist()
    if "extensions/__init__.py" in names:
      raise ValueError("wheel must contribute to the PEP 420 extensions namespace")
    (entry_file,) = (n for n in names if n.endswith(".dist-info/entry_points.txt"))
    entry_points = CaseSensitiveConfigParser(interpolation=None)
    entry_points.read_string(archive.read(entry_file).decode("utf-8"))
    if dict(entry_points[ENTRY_POINT_GROUP]) != {entry.name: entry.object}:
      raise ValueError("wheel entry point differs from producer metadata")
    module, _, class_name = entry.object.partition(":")
    runtime_id = project.coordinate.partition("/")[2]
    if entry.name.replace("_", "-") != runtime_id:
      raise ValueError(
        f"wheel entry point {entry.name!r} does not represent "
        f"the runtime identity {runtime_id!r}"
      )
    module_parts = module.split(".")
    if module_parts[:2] != ["extensions", entry.name]:
      raise ValueError(
        f"wheel entry point {entry.name!r} must live in "
        f"extensions.{entry.name}, got {module!r}"
      )
    module_path = "/".join(module_parts)
    sources = [
      path for path in (f"{module_path}.py", f"{module_path}/__init__.py") if path in names
    ]
    if len(sources) != 1:
      raise ValueError(f"expected one wheel module for {entry.object}")
    tree = ast.parse(archive.read(sources[0]), filename=sources[0])
    definitions = [
      node
      for node in tree.body
      if isinstance(node, ast.ClassDef) and node.name == class_name
    ]
    if len(definitions) != 1:
      raise ValueError(f"expected one entry class for {entry.object}")
    definition = definitions[0]
    ids = [kw.value for kw in definition.keywords if kw.arg == "ext_id"]
    declared_id = ids[0] if len(ids) == 1 else None
    if not isinstance(declared_id, ast.Constant) or not isinstance(declared_id.value, str):
      raise ValueError(f"{entry.object} must declare its literal ExtensionBase ext_id")
    if declared_id.value != runtime_id:
      raise ValueError(
        f"{entry.object} declares ext_id {declared_id.value!r}, "
        f"but {project.coordinate!r} requires {runtime_id!r}"
      )

  metadata = BytesParser().parsebytes(wheel.metadata, headersonly=True)
  wheel_dependencies = {
    str(Requirement(value)) for value in metadata.get_all("Requires-Dist", [])
  }
  source_dependencies = {str(Requirement(value)) for value in project.dependencies}
  if wheel_dependencies != source_dependencies:
    raise ValueError("wheel dependencies differ from pyproject")
  return definition


def check_sdk(revision: str) -> int:
  """Type-check today's extensions against the host they say can load them."""
  root = Path(__file__).resolve().parents[1]
  with tempfile.TemporaryDirectory(prefix="inkcre-host-") as directory:
    host = Path(directory)
    packages = ("app", "inkcre_core", "libs", "utils")
    archive = subprocess.check_output(  # noqa: S603 - read a local Git tree.
      ["git", "archive", "--format=zip", "--", revision, *packages], cwd=root
    )
    with zipfile.ZipFile(BytesIO(archive)) as source:
      source.extractall(host)
    # Read the SDK version without importing any code from the other revision.
    for statement in ast.parse((host / "app/version.py").read_bytes()).body:
      match statement:
        case ast.Assign(
          targets=[ast.Name(id="CORE_VERSION")], value=ast.Constant(value=str(version))
        ):
          sdk = SDKVersion(version)
          break
    else:
      raise ValueError(f"Cannot read CORE_VERSION at {revision}")
    targets = [
      file.parent.relative_to(root)
      for file in sorted((root / "extensions").glob("*/pyproject.toml"))
      if NpmSpec(read_project(file.parent).host_sdk_version).match(sdk)
    ]
    print(f"Python Host SDK {sdk} ({revision}) · {len(targets)} 个扩展", flush=True)
    if not targets:
      return 0
    checker = [
      "pyrefly",
      "check",
      "--config=pyproject.toml",
      "--output-format=min-text",
      "--disable-search-path-heuristics",
      "--enable-fallback-search-path=false",
      "--project-excludes=**/build/**",
    ]
    paths = ["--search-path", host, "--search-path", root]
    result = subprocess.run([*checker, *paths, *targets], cwd=root, check=False)  # noqa: S603
    if result.returncode:
      print(f"核对扩展是否依赖 {revision} 未提供的接口，并检查 host-sdk-version。")
    return result.returncode


def main() -> int:
  parser = argparse.ArgumentParser()
  subparsers = parser.add_subparsers(dest="command", required=True)
  metadata_parser = subparsers.add_parser("metadata")
  metadata_parser.add_argument("--project", type=Path, required=True)
  metadata_parser.add_argument("--source-repository", required=True)
  metadata_parser.add_argument("--source-revision", required=True)
  metadata_parser.add_argument("--build-id", required=True)
  verify_parser = subparsers.add_parser("verify-wheel")
  verify_parser.add_argument("--project", type=Path, required=True)
  verify_parser.add_argument("--wheel", type=Path, required=True)
  subparsers.add_parser("check-sdk", help="核对扩展声明兼容的宿主接口").add_argument(
    "revision", help="本地可读的宿主提交，如 origin/main"
  )
  args = parser.parse_args()
  if args.command == "check-sdk":
    return check_sdk(args.revision)

  project = read_project(args.project)
  if args.command == "metadata":
    print(
      json.dumps(
        {
          "coordinate": project.coordinate,
          "distribution": "python",
          "version": project.version,
          "project": project.project,
          "prepare": project.prepare_document(
            source_repository=args.source_repository,
            source_revision=args.source_revision,
            build_id=args.build_id,
          ),
        },
        separators=(",", ":"),
        sort_keys=True,
      )
    )
  else:
    verify_wheel(project, args.wheel)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
