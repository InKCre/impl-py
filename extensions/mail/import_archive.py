"""Preview or import EML, Maildir, and mbox on a trusted InKCre host."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import typing

from app.business.source import SourceManager
from app.business.source.config import resolve_writable_storage_async
from app.persistence.source.uow import SourceUnitOfWork, source_uow
from app.schemas.info_base.block import BlockForm
from app.schemas.source import SourceModel

from .archive import (
  ArchiveFormat,
  ArchiveParseError,
  ArchiveReadError,
  ParsedArchiveMessage,
  parse_archive_message,
  read_archive,
)
from .archive_original import ArchiveOriginalError, ensure_archive_original
from .archive_source import ArchiveSource, MailArchiveConfig
from .reconcile import MailGraphReconciler, _persisted_id
from .resolver import resolve_mime_content
from .schema import CanonicalMailbox


ARCHIVE_SOURCE_TYPE = "extensions.mail.archive_source.ArchiveSource"


async def register_archive_source() -> None:
  await SourceManager.sync_source_types_async({ARCHIVE_SOURCE_TYPE: ArchiveSource})


async def _archive_source(uow: SourceUnitOfWork, archive: str) -> SourceModel:
  sources, _ = await uow.sources.list_sources(limit=None, cursor=None)
  matches = [
    source
    for source in sources
    if source.type == ARCHIVE_SOURCE_TYPE and source.config.get("name") == archive
  ]
  if len(matches) > 1:
    raise ValueError(f"Multiple Mail archive Sources named {archive!r}")
  if matches:
    return matches[0]
  source = SourceModel(
    type=ARCHIVE_SOURCE_TYPE,
    nickname=archive,
    config=MailArchiveConfig(name=archive).model_dump(),
  )
  await uow.sources.save(source)
  return source


@dataclass(frozen=True)
class ArchiveApplyResult:
  email_id: int
  created: bool
  original_id: int


async def apply_archive_message(
  parsed: ParsedArchiveMessage, *, archive: str, mailbox: str
) -> ArchiveApplyResult:
  """One transaction per message, including MIME children and the original file."""
  async with AsyncExitStack() as writes, source_uow() as uow:
    await uow.graph.blocks.acquire_transaction_lock("extensions.mail.archive-import.v1")
    source = await _archive_source(uow, archive)
    reconciler = await MailGraphReconciler.for_source(uow, source)
    box = await reconciler.ensure_mailbox_anchor(CanonicalMailbox(name=mailbox))
    email, parts = await reconciler.reconcile_archive_message(box, parsed.fact)
    if parts is not None:
      for part in parsed.fact.mime_parts:
        metadata = parts[part.part_id]
        resolver_id, content = resolve_mime_content(
          part.metadata, parsed.attachments[part.part_id]
        )
        storage = await resolve_writable_storage_async(source, uow)
        write_pointer = await writes.enter_async_context(storage.prepare_write(content))
        pointer = await write_pointer(uow.graph.storage)
        child = await uow.graph.blocks.create(
          BlockForm(storage=storage.storage_id, resolver=resolver_id, content=pointer)
        )
        await uow.graph.relations.create(
          _persisted_id(metadata), _persisted_id(child), "content"
        )
    original = await ensure_archive_original(uow, writes, source, email, parsed)
    return ArchiveApplyResult(
      _persisted_id(email), parts is not None, _persisted_id(original)
    )


def _safe_error(stage: str, error: Exception) -> str:
  if isinstance(error, (ArchiveReadError, ArchiveParseError, ArchiveOriginalError)):
    return str(error)
  # Exceptions from database, storage, or email internals may contain
  # credentials or private message bytes. Report the operation and class only.
  descriptions = {
    "read": "Cannot read archive",
    "parse": "Cannot parse message",
    "persist": "Cannot save email",
  }
  return f"{descriptions[stage]} ({type(error).__name__})"


def _report(value: dict) -> None:
  print(json.dumps(value, ensure_ascii=False), flush=True)


async def import_archive(
  path: Path, *, format_: ArchiveFormat, archive: str, mailbox: str, apply: bool
) -> int:
  counts: Counter[str] = Counter()
  registered = False
  try:
    for item in read_archive(path, format_):
      stage = "read" if item.raw is None else "parse"
      try:
        parsed = parse_archive_message(item)
        result: dict[str, object] = {
          "location": item.location,
          "sha256": parsed.fact.archive_sha256,
          "bodies": len(parsed.fact.bodies),
          "attachments": len(parsed.attachments),
          "warnings": list(parsed.warnings),
        }
        if apply:
          stage = "persist"
          if not registered:
            await register_archive_source()
            registered = True
          persisted = await apply_archive_message(parsed, archive=archive, mailbox=mailbox)
          status = "imported" if persisted.created else "existing"
          result["block"] = persisted.email_id
          result["original"] = persisted.original_id
        else:
          status = "parsed"
      except Exception as error:
        status = "error"
        result = {
          "location": item.location,
          "stage": stage,
          "error": _safe_error(stage, error),
        }
      counts[status] += 1
      _report({**result, "status": status})
  except (OSError, ValueError) as error:
    counts["error"] += 1
    _report(
      {
        "location": str(path),
        "status": "error",
        "stage": "read",
        "error": _safe_error("read", error),
      }
    )
  _report(
    {
      "status": "summary",
      "applied": apply,
      "archive": archive,
      "mailbox": mailbox,
      "counts": dict(counts),
    }
  )
  return 1 if counts["error"] else 0


async def _main(args: argparse.Namespace) -> int:
  options = dict(
    format_=typing.cast(ArchiveFormat, args.format),
    archive=args.archive,
    mailbox=args.mailbox,
    apply=args.apply,
  )
  if not args.apply:
    return await import_archive(args.path, **options)

  from app.core import CORE

  try:
    with CORE.bind():
      return await import_archive(args.path, **options)
  finally:
    await CORE.engine.dispose()


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("path", type=Path)
  parser.add_argument(
    "--format", choices=("auto", "eml", "maildir", "mbox"), default="auto"
  )
  parser.add_argument("--archive", default="Local mail", help="Stable archive Source name")
  parser.add_argument(
    "--mailbox", default="Imported", help="Mailbox name within this archive"
  )
  parser.add_argument(
    "--apply", action="store_true", help="Write to the configured InKCre database"
  )
  args = parser.parse_args()
  args.archive = args.archive.strip()
  args.mailbox = args.mailbox.strip()
  if not args.archive or not args.mailbox:
    parser.error("--archive and --mailbox must be nonempty")
  return asyncio.run(_main(args))


if __name__ == "__main__":
  raise SystemExit(main())
