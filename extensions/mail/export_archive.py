"""Export selected archive Email Blocks as a new, independent local Maildir."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .archive import _MAILDIR_FLAGS
from .archive_original import ArchiveOriginal, ArchiveOriginalError, read_archive_original


def _maildir_location(email_id: int, original: ArchiveOriginal) -> tuple[Path, list[str]]:
  filename = f"{email_id}-{original.digest}.eml"
  snapshots = {
    frozenset(flag.name.casefold() for flag in membership.flags)
    for membership in original.memberships
  }
  if len(snapshots) != 1:
    return Path("new", filename), ["Mailbox flags disagree; exported as a new message"]

  flags = snapshots.pop()
  mapping = {flag.casefold(): code for code, flag in _MAILDIR_FLAGS.items()}
  warnings = (
    ["Some archive flags have no Maildir representation"] if flags - mapping.keys() else []
  )
  codes = "".join(sorted(mapping[flag] for flag in flags if flag in mapping))
  location = Path("cur", f"{filename}:2,{codes}") if codes else Path("new", filename)
  return location, warnings


def _report(value: dict) -> None:
  print(json.dumps(value, ensure_ascii=False), flush=True)


def _publish(stage: Path, output: Path) -> None:
  # Reserve the name without overwriting an existing directory, then replace
  # our empty placeholder with the fully prepared Maildir.
  output.mkdir(mode=0o700)
  try:
    stage.rename(output)
  except OSError:
    output.rmdir()
    raise


async def export_archive(output: Path, blocks: list[int]) -> int:
  if os.path.lexists(output):
    _report(
      {"status": "error", "output": str(output), "error": "Output path already exists"}
    )
    return 1

  reports: list[dict[str, object]] = []
  try:
    with TemporaryDirectory(prefix=".inkcre-mail-export-", dir=output.parent) as temporary:
      stage = Path(temporary) / "maildir"
      stage.mkdir(mode=0o700)
      for folder in ("cur", "new", "tmp"):
        (stage / folder).mkdir(mode=0o700)

      for email_id in dict.fromkeys(blocks):
        try:
          original = await read_archive_original(email_id)
        except Exception as error:
          message = (
            str(error)
            if isinstance(error, ArchiveOriginalError)
            else f"Cannot read original EML ({type(error).__name__})"
          )
          _report({"status": "error", "block": email_id, "error": message})
          return 1
        location, warnings = _maildir_location(email_id, original)
        fd = os.open(stage / location, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
          stream.write(original.raw)
        reports.append(
          {
            "status": "exported",
            "block": email_id,
            "original": original.original_id,
            "sha256": original.digest,
            "file": str(location),
            "warnings": warnings,
          }
        )

      _publish(stage, output)
  except OSError as error:
    _report(
      {
        "status": "error",
        "output": str(output),
        "error": f"Cannot write Maildir ({type(error).__name__})",
      }
    )
    return 1

  for report in reports:
    _report(report)
  _report({"status": "summary", "output": str(output), "exported": len(reports)})
  return 0


async def _main(args: argparse.Namespace) -> int:
  from app.core import CORE

  try:
    with CORE.bind():
      return await export_archive(args.output, args.block)
  finally:
    await CORE.engine.dispose()


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("output", type=Path, help="New Maildir directory (must not exist)")
  parser.add_argument(
    "--block", action="append", type=int, required=True, help="Archive Email Block ID"
  )
  args = parser.parse_args()
  if any(block <= 0 for block in args.block):
    parser.error("--block must be a positive Block ID")
  return asyncio.run(_main(args))


if __name__ == "__main__":
  raise SystemExit(main())
