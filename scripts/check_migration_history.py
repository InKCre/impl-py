"""Check migration history offline or record new revisions after reviewing them."""

import argparse
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Annotated
import warnings

from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from pydantic import BaseModel, Field


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("migrations/revision-integrity.json")
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Filename = Annotated[str, Field(pattern=r"^[^/\\]+\.py$")]


class RevisionManifest(BaseModel, strict=True, extra="allow", hide_input_in_errors=True):
  format: int = Field(ge=1, le=2)
  baseline: str | None = Field(default=None, min_length=1)
  previous_manifest_sha256: Digest | None = None
  revisions: dict[Filename, Digest]


def load_manifest(content: bytes, source: str) -> RevisionManifest:
  try:
    manifest = RevisionManifest.model_validate_json(content)
  except ValueError as error:
    raise ValueError(f"{source}: {error}") from error
  if manifest.format == 2 and not (manifest.baseline and manifest.previous_manifest_sha256):
    raise ValueError(f"{source} has invalid hard-cut metadata")
  return manifest


def git(*args: str) -> bytes:
  try:
    return subprocess.check_output(["git", *args], cwd=PROJECT_ROOT, stderr=subprocess.PIPE)  # noqa: S603
  except subprocess.CalledProcessError as error:
    detail = error.stderr.decode(errors="replace").strip()
    raise ValueError(f"git {' '.join(args)}: {detail}") from error


def compare_base(current: RevisionManifest, ref: str) -> str:
  """Only a new manifest format may intentionally replace the entire baseline."""
  no_manifest = f"Migration integrity baseline bootstrapped; {ref} has no manifest"
  if ref and not ref.strip("0"):
    return no_manifest
  commit = (
    git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
  )
  if not git("ls-tree", commit, "--", MANIFEST.as_posix()):
    return no_manifest

  raw = git("cat-file", "blob", f"{commit}:{MANIFEST.as_posix()}")
  base = load_manifest(raw, f"{ref}:{MANIFEST}")
  if (
    current.format == base.format + 1
    and current.previous_manifest_sha256 == sha256(raw).hexdigest()
  ):
    return f"Migration hard cut {current.baseline} is linked to {ref}"
  if current.model_dump(exclude={"revisions"}) != base.model_dump(exclude={"revisions"}):
    raise ValueError(f"migration baseline is not linked to the base manifest at {ref}")
  changed = sorted(base.revisions.items() - current.revisions.items())
  if changed:
    raise ValueError(
      "changed protected manifest entry: " + ", ".join(name for name, _ in changed)
    )
  return f"Migration history is append-only relative to {ref}"


def check_graph(sources: dict[str, bytes]) -> None:
  try:
    # Check precisely the hashed source, even after a same-size edit within one second.
    with TemporaryDirectory() as snapshot, warnings.catch_warnings():
      for name, data in sources.items():
        (Path(snapshot) / name).write_bytes(data)
      scripts = ScriptDirectory(snapshot, version_locations=[snapshot])
      # Alembic warns before overwriting a duplicate or failing on a missing parent.
      warnings.filterwarnings(
        "error", category=UserWarning, module=r"alembic\.script\.revision"
      )
      revisions = list(scripts.walk_revisions())
  except Exception as error:
    raise ValueError(f"cannot load migration graph: {error}") from error
  for script in revisions:
    if not isinstance(script.revision, str) or not script.revision.strip():
      raise ValueError(f"invalid revision identifier: {Path(script.path).name}")
  for label, ids in (("base", scripts.get_bases()), ("head", scripts.get_heads())):
    if len(ids) != 1:
      raise ValueError(
        f"expected one migration {label}, found {len(ids)}: {', '.join(ids)}"
      )
  unseen = sources.keys() - {Path(s.path).name for s in revisions}
  if unseen:
    raise ValueError("not in Alembic graph: " + ", ".join(sorted(unseen)))


def check(record: bool, base_ref: str | None) -> str:
  path = PROJECT_ROOT / MANIFEST
  current = load_manifest(path.read_bytes(), str(MANIFEST))
  scripts = ScriptDirectory.from_config(Config(PROJECT_ROOT / "alembic.ini"))
  sources = {
    p.name: p.read_bytes()
    for p in sorted(Path(scripts.versions).glob("*.py"))
    if p.is_file()
  }
  files = {name: sha256(src).hexdigest() for name, src in sources.items()}
  violations = [
    f"{'modified' if name in files else 'missing'} revision: {name}"
    for name, digest in sorted(current.revisions.items())
    if files.get(name) != digest
  ]
  if violations:
    raise ValueError("\n".join(violations))
  check_graph(sources)
  new = sorted(files.keys() - current.revisions.keys())
  if not record:
    if new:
      raise ValueError(
        "unrecorded revision: "
        + ", ".join(new)
        + "\nReview the new revisions, then run pdm run db:record."
      )
    if base_ref is not None:
      return compare_base(current, base_ref)
    return "Migration revision integrity manifest is current"
  if not new:
    return "No new migration revisions to record"
  current.revisions = files
  path.write_text(current.model_dump_json(indent=2, exclude_unset=True) + "\n")
  return f"Recorded {len(new)} new migration revision(s):\n  " + "\n  ".join(new)


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument(
    "--record-new",
    action="store_true",
    help="Append new revisions without changing protected ones.",
  )
  mode.add_argument(
    "base_ref",
    nargs="?",
    metavar="BASE_REF",
    help="Also compare the manifest with a Git commit, e.g. origin/main.",
  )
  args = parser.parse_args()
  try:
    print(check(args.record_new, args.base_ref))
  except (OSError, ValueError, CommandError) as error:
    print(f"ERROR: {error}", file=sys.stderr)
    return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
