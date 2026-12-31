from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path
from shutil import copyfile, copytree, ignore_patterns
import subprocess
import sys
from tempfile import TemporaryDirectory

from inkcre_extension_toolkit.preview import PreviewInventory, PythonPreviewDistribution
from inkcre_extension_toolkit.python_distribution import finalize_wheel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.version import REVIEWED_READERS
from scripts.extension_distribution import read_project, verify_wheel
from scripts.release import discover_projects


class PreviewBuildError(RuntimeError):
  """The checked source cannot produce one unambiguous preview input set."""


def _build_distribution(source: Path, bundle: Path) -> PythonPreviewDistribution:
  key = source.name
  manifest = source / "pyproject.toml"
  project = read_project(source)
  raw = bundle / "raw" / key
  try:
    subprocess.run(  # noqa: S603 -- build the selected local project, without a shell
      [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", raw, source],
      capture_output=True,
      text=True,
      check=True,
    )
    wheels = list(raw.glob("*.whl"))
    if len(wheels) != 1:
      raise PreviewBuildError(f"{key} produced {len(wheels)} wheels instead of one")
    wheel = finalize_wheel(manifest, wheels[0], bundle / "wheels" / key)
    entry = verify_wheel(project, wheel)
    if project.version not in REVIEWED_READERS.get(project.coordinate, ()) and any(
      isinstance(node, ast.FunctionDef) and node.name == "_init_resolvers"
      for node in entry.body
    ):
      print(
        f"{project.coordinate}@{project.version} 尚未审查停用后的历史读取。"
        "核对解码器及旧内容样本后更新 app/version.py，详见 "
        "docs/40-deployment/first-party-extension-distribution.md。",
        file=sys.stderr,
      )
  except subprocess.CalledProcessError as error:
    raise PreviewBuildError(
      f"{key}: {error.stdout or ''}{error.stderr or error}"
    ) from error
  except ValueError as error:
    raise PreviewBuildError(f"{key}: {error}") from error
  producer = copyfile(manifest, wheel.parent / manifest.name)
  return PythonPreviewDistribution(
    kind="python",
    producer=producer.relative_to(bundle).as_posix(),
    artifact=wheel.relative_to(bundle).as_posix(),
  )


def build_preview_inputs(output_directory: Path, extension: str | None = None) -> Path:
  """Only expose the complete set of verified wheels and their original manifests."""
  projects = discover_projects(extensions_only=True)
  if extension is not None:
    projects = tuple(project for project in projects if project.key == extension)
    if not projects:
      raise PreviewBuildError(f"unknown Extension producer: {extension}")
  output = output_directory.absolute()
  if output.exists() or output.is_symlink():
    raise PreviewBuildError(f"output already exists: {output}")
  output.parent.mkdir(parents=True, exist_ok=True)
  with TemporaryDirectory(prefix=".inkcre-build-", dir=output.parent) as directory:
    bundle = Path(directory) / "bundle"
    distributions = []
    for project in projects:
      # setuptools reuses build/lib, even after a source file has been removed.
      source = copytree(
        project.directory,
        Path(directory) / "sources" / project.key,
        ignore=ignore_patterns(
          ".*", "build", "dist", "*.egg-info", "__pycache__", "AGENTS.local.md"
        ),
      )
      distributions.append(_build_distribution(source, bundle))
    inventory = PreviewInventory(schema_version=1, distributions=tuple(distributions))
    (bundle / "extensions.json").write_text(
      inventory.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    bundle.rename(output)
  return output / "extensions.json"


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--output", type=Path, required=True)
  parser.add_argument("--extension", help="Build only the named producer, such as rss")
  args = parser.parse_args()
  os.environ.setdefault("SOURCE_DATE_EPOCH", "315532800")
  try:
    print(build_preview_inputs(args.output, args.extension))
  except (PreviewBuildError, ValueError) as error:
    parser.exit(1, f"{error}\n")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
