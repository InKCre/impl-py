from __future__ import annotations

import argparse
import ast
import configparser
from email.parser import BytesParser
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import tomllib
import typing
import zipfile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version
from semantic_version import NpmSpec, Version as SDKVersion


ENTRY_POINT_GROUP = "inkcre.core.extensions"
_NAME_PATTERN = re.compile(
  r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?/"
  r"[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$"
)


class ProducerProject(typing.NamedTuple):
  coordinate: str
  nickname: str
  version: str
  project: str
  host_sdk: str
  host_sdk_version: str
  entry_name: str
  entry_object: str
  dependencies: tuple[str, ...]

  def prepare_document(
    self,
    *,
    source_repository: str,
    source_revision: str,
    build_id: str,
  ) -> dict[str, object]:
    return {
      "nickname": self.nickname,
      "version": self.version,
      "python": {
        "project": self.project,
        "host_sdk": self.host_sdk,
        "host_sdk_version": self.host_sdk_version,
        "entry_point": {
          "group": ENTRY_POINT_GROUP,
          "name": self.entry_name,
          "object": self.entry_object,
        },
        "source_repository": source_repository,
        "source_revision": source_revision,
        "build_id": build_id,
      },
    }


class CaseSensitiveConfigParser(configparser.ConfigParser):
  def optionxform(self, optionstr: str) -> str:
    return optionstr


def read_project(project_directory: Path) -> ProducerProject:
  pyproject = project_directory / "pyproject.toml"
  value = tomllib.loads(pyproject.read_text(encoding="utf-8"))
  project = value.get("project")
  producer = value.get("tool", {}).get("inkcre-extension")
  if not isinstance(project, dict) or not isinstance(producer, dict):
    raise ValueError(f"{pyproject} omits project or tool.inkcre-extension")
  entry_groups = project.get("entry-points")
  entries = entry_groups.get(ENTRY_POINT_GROUP) if isinstance(entry_groups, dict) else None
  if not isinstance(entries, dict) or len(entries) != 1:
    raise ValueError(f"{pyproject} must declare exactly one Core Extension entry point")
  entry_name, entry_object = next(iter(entries.items()))
  required_strings = {
    "coordinate": producer.get("name"),
    "nickname": producer.get("nickname"),
    "version": project.get("version"),
    "project": project.get("name"),
    "host_sdk": producer.get("host-sdk"),
    "host_sdk_version": producer.get("host-sdk-version"),
    "entry_name": entry_name,
    "entry_object": entry_object,
  }
  if any(not isinstance(item, str) or not item for item in required_strings.values()):
    raise ValueError(f"{pyproject} contains incomplete producer metadata")
  if _NAME_PATTERN.fullmatch(typing.cast(str, required_strings["coordinate"])) is None:
    raise ValueError(f"{pyproject} contains a noncanonical Extension Name")
  if required_strings["host_sdk"] != "core-py":
    raise ValueError(f"{pyproject} targets another Host SDK")
  try:
    NpmSpec(typing.cast(str, required_strings["host_sdk_version"]))
  except ValueError as error:
    raise ValueError(f"{pyproject} contains an invalid Host SDK SemVer range") from error
  Version(typing.cast(str, required_strings["version"]))
  dependencies = project.get("dependencies", [])
  if not isinstance(dependencies, list) or any(
    not isinstance(dependency, str) for dependency in dependencies
  ):
    raise ValueError(f"{pyproject} dependencies must be strings")
  return ProducerProject(
    **typing.cast(dict[str, str], required_strings),
    dependencies=tuple(dependencies),
  )


def verify_wheel(project: ProducerProject, wheel_path: Path) -> None:
  with zipfile.ZipFile(wheel_path) as archive:
    names = archive.namelist()
    if len(names) != len(set(names)):
      raise ValueError("wheel contains duplicate members")
    for name in names:
      path = PurePosixPath(name)
      if path.is_absolute() or "\\" in name or ".." in path.parts:
        raise ValueError("wheel contains an unsafe member")
    if "extensions/__init__.py" in names:
      raise ValueError("wheel must contribute to the PEP 420 extensions namespace")
    dist_info = {
      name.split("/", 1)[0] for name in names if name.endswith(".dist-info/METADATA")
    }
    if len(dist_info) != 1:
      raise ValueError("wheel must contain exactly one METADATA record")
    dist_info_directory = dist_info.pop()
    metadata = BytesParser().parsebytes(archive.read(f"{dist_info_directory}/METADATA"))
    entry_points = CaseSensitiveConfigParser(interpolation=None)
    entry_points.read_string(
      archive.read(f"{dist_info_directory}/entry_points.txt").decode("utf-8")
    )
    module, _, class_name = project.entry_object.partition(":")
    runtime_id = project.coordinate.partition("/")[2]
    if project.entry_name.replace("_", "-") != runtime_id:
      raise ValueError(
        f"wheel entry point {project.entry_name!r} does not represent "
        f"the runtime identity {runtime_id!r}"
      )
    module_parts = module.split(".")
    if module_parts[:2] != ["extensions", project.entry_name]:
      raise ValueError(
        f"wheel entry point {project.entry_name!r} must live in "
        f"extensions.{project.entry_name}, got {module!r}"
      )
    module_path = "/".join(module_parts)
    sources = [
      path for path in (f"{module_path}.py", f"{module_path}/__init__.py") if path in names
    ]
    if len(sources) != 1:
      raise ValueError(f"expected one wheel module for {project.entry_object}")
    tree = ast.parse(archive.read(sources[0]), filename=sources[0])
    declarations = [
      keyword.value
      for definition in tree.body
      if isinstance(definition, ast.ClassDef) and definition.name == class_name
      for keyword in definition.keywords
      if keyword.arg == "ext_id"
    ]
    declared_id = declarations[0] if len(declarations) == 1 else None
    if not isinstance(declared_id, ast.Constant) or not isinstance(declared_id.value, str):
      raise ValueError(
        f"{project.entry_object} must declare its literal ExtensionBase ext_id"
      )
    if declared_id.value != runtime_id:
      raise ValueError(
        f"{project.entry_object} declares ext_id {declared_id.value!r}, "
        f"but {project.coordinate!r} requires {runtime_id!r}"
      )

  if canonicalize_name(metadata["Name"]) != canonicalize_name(project.project):
    raise ValueError("wheel Project Name differs from pyproject")
  if Version(metadata["Version"]) != Version(project.version):
    raise ValueError("wheel version differs from Extension Release")
  wheel_dependencies = {
    str(Requirement(value)) for value in metadata.get_all("Requires-Dist", [])
  }
  source_dependencies = {str(Requirement(value)) for value in project.dependencies}
  if wheel_dependencies != source_dependencies:
    raise ValueError("wheel dependencies differ from pyproject")
  if not entry_points.has_section(ENTRY_POINT_GROUP):
    raise ValueError("wheel omits the Core Extension entry-point group")
  if dict(entry_points[ENTRY_POINT_GROUP]) != {project.entry_name: project.entry_object}:
    raise ValueError("wheel entry point differs from producer metadata")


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
