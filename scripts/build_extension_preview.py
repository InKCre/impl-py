"""Build first-party Extension wheels and write a portable Toolkit preview inventory."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys

from release import PROJECT_ROOT, discover_projects  # pyrefly: ignore[missing-module-attribute]


class PreviewBuildError(RuntimeError):
  """The checked source cannot produce one unambiguous preview input set."""


def _build_wheel(project_directory: Path, output_directory: Path) -> Path:
  output_directory.mkdir(parents=True)
  environment = os.environ.copy()
  environment.setdefault("SOURCE_DATE_EPOCH", "315532800")
  result = subprocess.run(  # noqa: S603 -- arguments are structured and never use a shell
    [
      sys.executable,
      "-m",
      "build",
      "--wheel",
      "--no-isolation",
      "--outdir",
      str(output_directory),
      str(project_directory),
    ],
    cwd=PROJECT_ROOT,
    env=environment,
    check=False,
    capture_output=True,
    text=True,
  )
  if result.returncode != 0:
    detail = (result.stderr or result.stdout).strip()
    raise PreviewBuildError(
      f"could not build {project_directory.name}: {detail or f'exit {result.returncode}'}"
    )
  wheels = tuple(sorted(output_directory.glob("*.whl")))
  if len(wheels) != 1:
    raise PreviewBuildError(
      f"{project_directory.name} produced {len(wheels)} wheels instead of exactly one"
    )
  return wheels[0]


def _finalize_wheel(project_directory: Path, wheel: Path, output_directory: Path) -> Path:
  result = subprocess.run(  # noqa: S603 -- arguments are structured and never use a shell
    [
      "inkcre-ext",
      "python",
      "wheel",
      "finalize",
      "--project",
      str(project_directory / "pyproject.toml"),
      "--wheel",
      str(wheel),
      "--output-dir",
      str(output_directory),
    ],
    cwd=PROJECT_ROOT,
    check=False,
    capture_output=True,
    text=True,
  )
  if result.returncode != 0:
    detail = (result.stderr or result.stdout).strip()
    raise PreviewBuildError(
      f"could not finalize {project_directory.name}: "
      f"{detail or f'exit {result.returncode}'}"
    )
  wheels = tuple(sorted(output_directory.glob("*.whl")))
  if len(wheels) != 1:
    raise PreviewBuildError(
      f"{project_directory.name} finalized {len(wheels)} wheels instead of exactly one"
    )
  return wheels[0]


def build_preview_inputs(output_directory: Path, extension: str | None = None) -> Path:
  """Build all discovered producers or one selected producer into a fresh directory."""

  projects = discover_projects(extensions_only=True)
  if extension is not None:
    projects = tuple(project for project in projects if project.key == extension)
    if not projects:
      raise PreviewBuildError(f"unknown Extension producer: {extension}")
  output_directory = output_directory.resolve()
  if output_directory.exists():
    raise PreviewBuildError(f"output already exists: {output_directory}")
  output_directory.mkdir(parents=True)
  distributions: list[dict[str, str]] = []
  for project in projects:
    raw_wheel = _build_wheel(project.directory, output_directory / "raw" / project.key)
    wheel = _finalize_wheel(
      project.directory,
      raw_wheel,
      output_directory / "wheels" / project.key,
    )
    producer = wheel.parent / "pyproject.toml"
    copyfile(project.directory / producer.name, producer)
    distributions.append(
      {
        "kind": "python",
        "producer": producer.relative_to(output_directory).as_posix(),
        "artifact": wheel.relative_to(output_directory).as_posix(),
      }
    )
  inventory = output_directory / "extensions.json"
  inventory.write_text(
    json.dumps(
      {"schema_version": 1, "distributions": distributions},
      indent=2,
      sort_keys=True,
    )
    + "\n",
    encoding="utf-8",
  )
  return inventory


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--output", type=Path, required=True)
  parser.add_argument("--extension", help="Build only the named producer, such as rss")
  args = parser.parse_args()
  print(build_preview_inputs(args.output, args.extension))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
