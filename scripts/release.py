from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS_DIRECTORY = PROJECT_ROOT / "extensions"
CHANGELOG_NAME = "CHANGELOG.md"
FRAGMENTS_NAME = ".changes"
BUMPS = {
  "added": "minor",
  "changed": "patch",
  "deprecated": "minor",
  "removed": "breaking",
  "fixed": "patch",
  "security": "patch",
}
_FRAGMENT_PATTERN = re.compile(rf"^(?:[+][^.]+|[^+.][^.]*)[.]({'|'.join(BUMPS)})[.]md$")


class ReleaseContractError(RuntimeError):
  """The repository cannot produce an unambiguous project Release."""


@dataclass(frozen=True, order=True)
class SemanticVersion:
  major: int
  minor: int
  patch: int

  @classmethod
  def parse(cls, value: str) -> SemanticVersion:
    match = re.fullmatch(r"(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)", value)
    if match is None:
      raise ReleaseContractError(f"{value!r} is not a canonical stable SemVer")
    return cls(*(int(part) for part in match.groups()))

  def bump(self, kind: str) -> SemanticVersion:
    if kind == "major" or (kind == "breaking" and self.major):
      return SemanticVersion(self.major + 1, 0, 0)
    if kind in {"minor", "breaking"}:
      return SemanticVersion(self.major, self.minor + 1, 0)
    return SemanticVersion(self.major, self.minor, self.patch + 1)

  def __str__(self) -> str:
    return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class ReleaseProject:
  key: str
  directory: Path
  coordinate: str
  version: SemanticVersion
  extension: bool

  @property
  def changelog(self) -> Path:
    return self.directory / CHANGELOG_NAME

  @property
  def fragments(self) -> Path:
    return self.directory / FRAGMENTS_NAME


def discover_projects(*, extensions_only: bool = False) -> tuple[ReleaseProject, ...]:
  roots = {} if extensions_only else {PROJECT_ROOT: "core", PROJECT_ROOT / "cli": "cli"}
  projects: list[ReleaseProject] = []
  for directory in (*roots, *sorted(EXTENSIONS_DIRECTORY.iterdir())):
    file = directory / "pyproject.toml"
    extension = directory not in roots
    if extension and not file.is_file():
      continue
    value = tomllib.loads(file.read_text(encoding="utf-8"))
    producer = value.get("tool", {}).get("inkcre-extension") if extension else None
    if extension and not isinstance(producer, dict):
      continue
    project = value.get("project")
    if not isinstance(project, dict):
      raise ReleaseContractError(f"{file} omits [project]")
    version = project.get("version")
    if not isinstance(version, str):
      raise ReleaseContractError(f"{file} omits project.version")
    coordinate = (
      producer.get("name")
      if isinstance(producer, dict)
      else project.get("name", "inkcre-core")
    )
    if not isinstance(coordinate, str):
      missing = "Extension identity" if extension else "project.name"
      raise ReleaseContractError(f"{file} omits {missing}")
    projects.append(
      ReleaseProject(
        roots.get(directory, directory.name),
        directory,
        coordinate,
        SemanticVersion.parse(version),
        extension,
      )
    )
  if not projects:
    raise ReleaseContractError("no release projects were discovered")
  return tuple(projects)


def project_by_key(key: str) -> ReleaseProject:
  try:
    return {project.key: project for project in discover_projects()}[key]
  except KeyError as error:
    raise ReleaseContractError(f"unknown release project {key!r}") from error


def _run(arguments: list[str], *, cwd: Path = PROJECT_ROOT, check: bool = True):
  result = subprocess.run(  # noqa: S603 -- structured arguments, no shell
    arguments, cwd=cwd, check=False, capture_output=True, text=True
  )
  if check and result.returncode != 0:
    detail = (result.stderr or result.stdout).strip()
    raise ReleaseContractError(f"{' '.join(arguments)} failed: {detail}")
  return result


def _git(*arguments: str, check: bool = True):
  return _run(["git", *arguments], check=check)


def _build(root: Path, project: ReleaseProject, version: SemanticVersion, *, draft: bool):
  target = root / project.directory.relative_to(PROJECT_ROOT)
  return _run(
    [
      sys.executable,
      "-m",
      "towncrier",
      "build",
      "--config",
      str(root / "towncrier.toml"),
      "--dir",
      str(target),
      "--version",
      str(version),
      "--draft" if draft else "--yes",
    ],
    cwd=root,
    check=not draft,
  )


def _plan(
  projects: tuple[ReleaseProject, ...], *, pending_only: bool
) -> tuple[dict[ReleaseProject, SemanticVersion], list[str]]:
  plan: dict[ReleaseProject, SemanticVersion] = {}
  problems: list[str] = []
  for project in projects:
    fragments = project.fragments
    files = (
      sorted(p for p in fragments.iterdir() if p.name != ".gitkeep" and p.is_file())
      if fragments.is_dir()
      else []
    )
    if pending_only and not files:
      continue
    if not project.changelog.is_file():
      problems.append(f"{project.key}: missing {CHANGELOG_NAME}")
      continue
    changes: set[str] = set()
    invalid: list[str] = []
    for path in files:
      match = _FRAGMENT_PATTERN.fullmatch(path.name)
      if match:
        changes.add(BUMPS[match.group(1)])
      else:
        invalid.append(f"{project.key}: invalid fragment name {path.name!r}")
      if not path.read_text(encoding="utf-8").strip():
        invalid.append(f"{project.key}: empty fragment {path.name!r}")
    if invalid or not files:
      problems.extend(invalid)
      continue
    result = _build(PROJECT_ROOT, project, project.version, draft=True)
    if result.returncode != 0:
      problems.append(f"{project.key}: {result.stderr.strip() or result.stdout.strip()}")
    bump = max(changes, key=("patch", "minor", "breaking").index)
    plan[project] = project.version.bump(bump)
  return plan, problems


def _raise_problems(problems: list[str]) -> None:
  if problems:
    raise ReleaseContractError("\n".join(f"- {problem}" for problem in problems))


def _show(revision: str, path: Path) -> str | None:
  relative = path.relative_to(PROJECT_ROOT).as_posix()
  result = _git("show", f"{revision}:{relative}", check=False)
  return result.stdout if result.returncode == 0 else None


def _changed_paths(base: str) -> tuple[str, ...]:
  # Both projects are affected by a move. Git otherwise quotes non-ASCII filenames.
  result = _git("diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD")
  return tuple(filter(None, result.stdout.split("\0")))


def _packaging_at(revision: str, file: str) -> object:
  content = _show(revision, PROJECT_ROOT / file)
  if content is None:
    return None
  value = tomllib.loads(content)
  project = value.get("project", {})
  if file == "pyproject.toml":
    dependencies = project.get("dependencies")
    return dependencies if isinstance(dependencies, list) else None
  project.pop("version", None)
  return (
    project,
    value.get("build-system"),
    value.get("tool", {}).get("pdm", {}).get("build"),
  )


def _affected(
  base: str, paths: tuple[str, ...], projects: tuple[ReleaseProject, ...]
) -> set[str]:
  affected: set[str] = set()
  extension_keys = {project.key for project in projects if project.extension}
  core_prefixes = ("inkcre_core/", "app/", "libs/", "migrations/", "utils/")
  core_files = {
    "run.py",
    "Dockerfile",
    "Procfile",
    "alembic.ini",
    ".python-version",
    ".github/workflows/artifact-publish.yml",
    ".github/workflows/production-deploy.yml",
    "scripts/automation/production_delivery.sh",
    "scripts/automation/runtime_artifact.sh",
    "scripts/automation/runtime_contract.sh",
    "scripts/container.py",
  }
  for path in paths:
    parts = path.split("/")
    if len(parts) >= 2 and parts[0] == "extensions" and parts[1] in extension_keys:
      if len(parts) >= 3 and parts[2] == "docs":
        continue
      if FRAGMENTS_NAME not in parts and parts[-1] != CHANGELOG_NAME:
        affected.add(parts[1])
    elif path.startswith(core_prefixes) or path in core_files:
      affected.add("core")
    elif path.startswith("cli/src/") or path in {"cli/README.md", "cli/LICENSE"}:
      affected.add("cli")
  for file, key in (("pyproject.toml", "core"), ("cli/pyproject.toml", "cli")):
    if file in paths and _packaging_at(base, file) != _packaging_at("HEAD", file):
      affected.add(key)
  return affected


def _version_at(project: ReleaseProject, revision: str) -> SemanticVersion | None:
  content = _show(revision, project.directory / "pyproject.toml")
  if content is None:
    return None
  value = tomllib.loads(content).get("project", {}).get("version")
  return SemanticVersion.parse(value) if isinstance(value, str) else None


def affected_projects(base: str) -> set[str]:
  return _affected(base, _changed_paths(base), discover_projects(extensions_only=True))


def _fragment_changed(project: ReleaseProject, changed_paths: tuple[str, ...]) -> bool:
  prefix = f"{project.fragments.relative_to(PROJECT_ROOT).as_posix()}/"
  return any(
    path.startswith(prefix) and not path.endswith("/.gitkeep") for path in changed_paths
  )


def check_release_contract(
  base: str | None = None, *, release_pr: bool = False, merged: bool = False
) -> None:
  projects = discover_projects()
  _, problems = _plan(projects, pending_only=False)
  if base is None:
    _raise_problems(problems)
    return

  paths = _changed_paths(base)
  previous = {project: _version_at(project, base) for project in projects}
  bumped = {p for p, version in previous.items() if version not in {None, p.version}}
  if merged:
    release_pr = bool(bumped)
  if release_pr:
    allowed = {
      (p.directory / name).relative_to(PROJECT_ROOT).as_posix()
      for p in projects
      for name in ("pyproject.toml", CHANGELOG_NAME)
    }
    prefixes = tuple(
      p.fragments.relative_to(PROJECT_ROOT).as_posix() + "/" for p in projects
    )
    unexpected = [
      path for path in paths if path not in allowed and not path.startswith(prefixes)
    ]
    if unexpected:
      problems.append("Release PR contains non-preparation paths: " + ", ".join(unexpected))
  affected = set() if release_pr else _affected(base, paths, projects)
  for project in projects:
    key = project.key
    changelog_changed = (
      previous[project] is not None
      and project.changelog.relative_to(PROJECT_ROOT).as_posix() in paths
    )
    if release_pr:
      if (project in bumped) != changelog_changed:
        problems.append(f"{key}: prepared version and changelog must change together")
      continue
    fragment_changed = _fragment_changed(project, paths)
    if key in affected and not fragment_changed:
      problems.append(f"{key}: delivered behavior changed without a fragment")
    if project in bumped or (
      changelog_changed and _show(base, project.changelog) is not None
    ):
      problems.append(f"{key}: feature changes cannot prepare a release")
    if key not in affected and fragment_changed:
      problems.append(f"{key}: fragment has no delivered project change")
  _raise_problems(problems)


def _replace_version(path: Path, version: SemanticVersion) -> None:
  content = path.read_text(encoding="utf-8")
  updated, count = re.subn(
    r'(?m)^(version = ")[^"]+("\s*)$', rf"\g<1>{version}\g<2>", content, count=1
  )
  if count != 1 or tomllib.loads(updated)["project"]["version"] != str(version):
    raise ReleaseContractError(f"could not replace project.version in {path}")
  path.write_text(updated, encoding="utf-8")


def _prepare(project_keys: tuple[str, ...]) -> dict[ReleaseProject, SemanticVersion]:
  projects = discover_projects()
  unknown = set(project_keys) - {p.key for p in projects}
  if unknown:
    raise ReleaseContractError(f"unknown release projects: {', '.join(sorted(unknown))}")
  selected = tuple(p for p in projects if not project_keys or p.key in project_keys)
  plan, problems = _plan(selected, pending_only=True)
  _raise_problems(problems)
  if not plan:
    return plan

  with tempfile.TemporaryDirectory(prefix="inkcre-release-") as temporary:
    root = Path(temporary)
    shutil.copy2(PROJECT_ROOT / "towncrier.toml", root / "towncrier.toml")
    for project, version in plan.items():
      target = root / project.directory.relative_to(PROJECT_ROOT)
      target.mkdir(parents=True, exist_ok=True)
      shutil.copy2(project.directory / "pyproject.toml", target)
      shutil.copy2(project.changelog, target)
      shutil.copytree(project.fragments, target / FRAGMENTS_NAME)
      _build(root, project, version, draft=False)
      _replace_version(target / "pyproject.toml", version)

    for project in plan:
      target = root / project.directory.relative_to(PROJECT_ROOT)
      shutil.copy2(target / "pyproject.toml", project.directory)
      shutil.copy2(target / CHANGELOG_NAME, project.directory)
      shutil.rmtree(project.fragments)
      source_fragments = target / FRAGMENTS_NAME
      if source_fragments.exists():
        shutil.copytree(source_fragments, project.fragments)
  return plan


def prepare(project_keys: tuple[str, ...] = ()) -> tuple[str, ...]:
  return tuple(p.key for p in _prepare(project_keys))


def version_changed(project: ReleaseProject, base: str) -> bool:
  return _version_at(project, base) not in {None, project.version}


def core_release_version(base: str, source: str) -> SemanticVersion | None:
  project = project_by_key("core")
  previous = _version_at(project, base)
  current = _version_at(project, source)
  if previous == current:
    return None
  if previous is None or current is None or current <= previous:
    raise ReleaseContractError("Core release must advance its stable version")
  old_changelog = _show(base, project.changelog) or ""
  new_changelog = _show(source, project.changelog) or ""
  heading = f"## {current} - "
  if any(line.startswith(heading) for line in old_changelog.splitlines()) or not any(
    line.startswith(heading) for line in new_changelog.splitlines()
  ):
    raise ReleaseContractError(f"Core changelog must add the entry for {current}")
  return current


def verify_artifact_unchanged(
  project: ReleaseProject, from_revision: str, to_revision: str
) -> None:
  relative = project.directory.relative_to(PROJECT_ROOT).as_posix() or "."
  exclusions = [
    f":(exclude){relative}/{CHANGELOG_NAME}",
    f":(exclude){relative}/{FRAGMENTS_NAME}/**",
  ]
  result = _git(
    "diff", "--quiet", from_revision, to_revision, "--", relative, *exclusions, check=False
  )
  if result.returncode == 1:
    raise ReleaseContractError(
      f"{project.key}: artifact input changed across publication boundary"
    )
  if result.returncode not in {0, 1}:
    raise ReleaseContractError(f"{project.key}: could not compare publication boundary")


def main() -> int:
  parser = argparse.ArgumentParser()
  commands = parser.add_subparsers(dest="command", required=True)
  projects = commands.add_parser("projects")
  projects.add_argument("--json", action="store_true")
  projects.add_argument("--extensions-only", action="store_true")
  check = commands.add_parser("check")
  check.add_argument("--base")
  check.add_argument("--release-pr", action="store_true")
  check.add_argument("--merged", action="store_true")
  prepare_parser = commands.add_parser("prepare")
  prepare_parser.add_argument("projects", nargs="*")
  prepare_parser.add_argument("--json", action="store_true")
  core_version = commands.add_parser("core-release-version")
  core_version.add_argument("--base", required=True)
  core_version.add_argument("--source", required=True)
  affected = commands.add_parser("affected")
  affected.add_argument("--base", required=True)
  changed = commands.add_parser("version-changed")
  changed.add_argument("--project", required=True)
  changed.add_argument("--base", required=True)
  unchanged = commands.add_parser("verify-artifact-unchanged")
  unchanged.add_argument("--project", required=True)
  unchanged.add_argument("--from", dest="from_revision", required=True)
  unchanged.add_argument("--to", dest="to_revision", required=True)
  args = parser.parse_args()
  try:
    if args.command == "projects":
      keys = [
        project.key for project in discover_projects(extensions_only=args.extensions_only)
      ]
      print(json.dumps(keys, separators=(",", ":")) if args.json else "\n".join(keys))
    elif args.command == "check":
      check_release_contract(args.base, release_pr=args.release_pr, merged=args.merged)
    elif args.command == "prepare":
      plan = _prepare(tuple(args.projects))
      if args.json:
        print(
          json.dumps(
            [
              {
                "project": p.key,
                "previous": str(p.version),
                "version": str(version),
                "changelog": p.changelog.relative_to(PROJECT_ROOT).as_posix(),
              }
              for p, version in plan.items()
            ]
          )
        )
      else:
        print("\n".join(p.key for p in plan))
    elif args.command == "core-release-version":
      version = core_release_version(args.base, args.source)
      if version is not None:
        print(version)
    elif args.command == "affected":
      print("\n".join(sorted(affected_projects(args.base))))
    elif args.command == "version-changed":
      print(str(version_changed(project_by_key(args.project), args.base)).lower())
    else:
      verify_artifact_unchanged(
        project_by_key(args.project), args.from_revision, args.to_revision
      )
  except ReleaseContractError as error:
    print(error, file=sys.stderr)
    return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
