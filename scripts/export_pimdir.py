#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["blake3>=1.0,<2"]
# ///
"""Inspect or export one remote source from a quiescent Pimdir store."""

import argparse
import base64
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
import errno
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys

# The standalone PEP 723 dependency is installed outside Core's environment.
from blake3 import blake3  # pyrefly: ignore[missing-import]


HASH = re.compile(r"[a-z2-7]{52}")
BODY_CHUNK = 1024 * 1024
STAMP_FILES = ("pimdir.db", "pimdir.db-wal", "pimdir.db-journal", "pimdir.db-shm")


class ExportError(Exception):
  """A safe-to-display failure that stops the export."""


def private_path(path: Path, *, directory: bool = False) -> os.stat_result:
  info = path.lstat()
  expected = stat.S_ISDIR if directory else stat.S_ISREG
  if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
    raise ExportError("Store must contain private, user-owned regular files/directories.")
  return info


def source_stamp(store: Path) -> tuple:
  stamps = []
  for name in STAMP_FILES:
    try:
      info = private_path(store / name)
    except FileNotFoundError:
      if name == "pimdir.db":
        raise ExportError("Missing pimdir.db.") from None
      stamps.append(None)
      continue
    if name in ("pimdir.db-wal", "pimdir.db-journal") and info.st_size:
      raise ExportError("Use a stopped, checkpointed store snapshot with no journal.")
    stamps.append(
      (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    )
  return tuple(stamps)


def validate_format(connection: sqlite3.Connection) -> sqlite3.Row:
  metadata = connection.execute("SELECT * FROM store_meta").fetchmany(2)
  if len(metadata) != 1 or metadata[0]["format"] != "pimdir":
    raise ExportError("The database is not a Pimdir store.")
  meta = metadata[0]
  marker = meta["format_version"] if "format_version" in meta.keys() else ""
  if not marker or re.fullmatch(r"storage-draft-[0-9]+", marker):
    raise ExportError(
      f"Earlier Pimdir format ({marker or 'unversioned draft'}); need storage-v1. "
      "Keep the store and sync pending writes with its earlier engine if possible."
    )
  version = connection.execute("PRAGMA user_version").fetchone()[0]
  if marker != f"storage-v{version}" or meta["version"] != version or version < 1:
    raise ExportError("Unknown Pimdir format or inconsistent SQLite schema version.")
  if meta["read_version"] != 1 or meta["hash_algo"] != "blake3":
    raise ExportError("Store needs a later Pimdir reader with compatible hashing.")
  if not re.fullmatch(r"[0-9a-f]{32}", meta["store_id"]) or meta["incarnation"] < 1:
    raise ExportError("Invalid Pimdir store identity.")
  return meta


@contextmanager
def snapshot(store: Path):
  private_path(store, directory=True)
  before = source_stamp(store)
  if sqlite3.sqlite_version_info < (3, 31, 0):
    raise ExportError("SQLite >= 3.31 is required to open an untrusted store safely.")
  uri = store.joinpath("pimdir.db").as_uri() + "?mode=ro&immutable=1"
  with closing(sqlite3.connect(uri, uri=True)) as connection:
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA foreign_keys=ON")
    if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
      connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    connection.execute("BEGIN")
    yield connection, validate_format(connection)
    if source_stamp(store) != before:
      raise ExportError("Store changed while reading. Use a quiescent snapshot.")


@contextmanager
def open_directory(name: str | Path, parent: int | None = None):
  descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
  try:
    yield descriptor
  finally:
    os.close(descriptor)


def private_fd(path: Path) -> int:
  return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def transfer_body(
  source_fd: int, object_hash: str, size: int, destination: Path | None
) -> str | None:
  """Verify the entire source object, retaining a copy only on a matching digest."""
  if not isinstance(object_hash, str) or not HASH.fullmatch(object_hash):
    return "invalid_object_hash"
  if not isinstance(size, int) or size < 0:
    return "invalid_object_size"

  try:
    with open_directory("objects", source_fd) as objects:
      with open_directory(object_hash[:2], objects) as shard:
        descriptor = os.open(
          object_hash, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=shard
        )
  except FileNotFoundError:
    return "missing_blob"
  except OSError as error:
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
      return "unsafe_blob_path"
    return "unreadable_blob"

  digest = blake3()
  length = 0
  info = os.fstat(descriptor)
  if not stat.S_ISREG(info.st_mode) or info.st_size != size:
    os.close(descriptor)
    return "corrupt_blob" if stat.S_ISREG(info.st_mode) else "unsafe_blob_path"
  with os.fdopen(descriptor, "rb") as body:
    with (
      os.fdopen(private_fd(destination), "wb") if destination else nullcontext() as output
    ):
      while True:
        try:
          chunk = body.read(BODY_CHUNK)
        except OSError:
          problem = "unreadable_blob"
          break
        if not chunk:
          computed = base64.b32encode(digest.digest()).decode("ascii").lower().rstrip("=")
          problem = None if length == size and computed == object_hash else "corrupt_blob"
          break
        length += len(chunk)
        if length > size:
          problem = "corrupt_blob"
          break
        digest.update(chunk)
        if output:
          output.write(chunk)
  if problem and destination:
    destination.unlink()
  return problem


COLLECTIONS = """
SELECT c.id, c.name, c.kind, c.parent,
       s.round_started_at IS NOT NULL AS open_round,
       s.covered_at IS NOT NULL AS covered,
       s.covered_since IS NOT NULL OR s.covered_until IS NOT NULL AS limited_coverage
FROM collections AS c
JOIN sources AS s ON s.collection = c.id
WHERE s.source = ?
ORDER BY c.id
"""

ITEMS = """
SELECT i.seq, i.deleted, i.retained_at IS NOT NULL AS retained,
       i.retained_by = ? AS retained_by_source,
       i.flags_known, i.marks, i.keywords, i.object AS object_id,
       i.conflicted AS shared_conflict,
       b.item IS NOT NULL AS bound, b.base_present,
       b.conflicted AS binding_conflict, b.owes, b.refusal IS NOT NULL AS refused,
       o.hash, o.size, s.component
FROM items AS i
LEFT JOIN bindings AS b ON b.item = i.id AND b.collection = i.collection AND b.source = ?
LEFT JOIN objects AS o ON o.id = i.object
LEFT JOIN summary AS s ON s.item = i.id
WHERE i.collection = ?
ORDER BY i.seq
"""

QUEUE = """
SELECT q.id, q.collection, q.target_collection, q.object IS NOT NULL AS has_body,
       CASE WHEN q.error IS NULL THEN 'pending'
            WHEN substr(q.error, 1, 13) = 'unconfirmed: ' THEN 'unconfirmed'
            ELSE 'parked' END AS state
FROM queue AS q
WHERE EXISTS (
  SELECT 1 FROM sources s
  WHERE s.source = ? AND s.collection IN (q.collection, q.target_collection)
)
ORDER BY q.id
"""


def candidate_path(kind: str, item: sqlite3.Row, directory: Path) -> Path | None:
  seq = item["seq"]
  if not isinstance(seq, int) or seq < 1:
    raise ExportError("Invalid Pimdir item sequence.")
  filename = f"{seq:012d}"
  if kind == "message/rfc822":
    if not 0 <= item["marks"] <= 31:
      raise ExportError("Invalid Pimdir mail flags.")
    if not item["flags_known"]:
      return directory / "maildir" / "new" / f"{filename}.eml"
    flags = "".join(
      flag
      for bit, flag in ((8, "D"), (4, "F"), (2, "R"), (1, "S"), (16, "T"))
      if item["marks"] & bit
    )
    return directory / "maildir" / "cur" / f"{filename}.eml:2,{flags}"
  if kind == "text/vcard":
    return directory / "contacts" / f"{filename}.vcf"
  if kind == "text/calendar":
    if item["component"] == "event":
      return directory / "events" / f"{filename}.ics"
    if item["component"] == "task":
      return directory / "tasks" / f"{filename}.ics"
  return None


def assess_item(
  source_fd: int, kind: str, item: sqlite3.Row, directory: Path, output: Path | None
) -> tuple[str | None, list[str]]:
  issues = []
  if item["deleted"]:
    return None, ["retained" if item["retained"] else "tombstone"]
  if not item["bound"]:
    return None, ["not_bound_to_source"]
  if item["shared_conflict"]:
    issues.append("shared_conflict")
  if item["binding_conflict"]:
    issues.append("binding_conflict")
  if not item["base_present"]:
    issues.append("pending_create")
  if item["owes"]:
    issues.append("unreconciled_binding")
  if item["refused"]:
    issues.append("remote_refusal")

  if item["component"] is None:
    issues.append("missing_summary")
  path = candidate_path(kind, item, directory)
  if path is None:
    issues.append("unsupported_item")
  if item["object_id"] is None:
    issues.append("missing_body")
  elif item["hash"] is None or item["size"] is None:
    issues.append("missing_object_row")
  else:
    eligible = path is not None and not (
      item["shared_conflict"] or item["binding_conflict"]
    )
    destination = output / path if output and eligible else None
    problem = transfer_body(source_fd, item["hash"], item["size"], destination)
    if problem:
      issues.append(problem)
    elif eligible:
      return path.as_posix(), issues
  return None, issues


def prepare_collection(output: Path, directory: Path, kind: str) -> None:
  collection = output / directory
  collection.mkdir(mode=0o700)
  if kind == "message/rfc822":
    maildir = collection / "maildir"
    maildir.mkdir(mode=0o700)
    for name in ("cur", "new", "tmp"):
      (maildir / name).mkdir(mode=0o700)
  elif kind == "text/vcard":
    (collection / "contacts").mkdir(mode=0o700)
  elif kind == "text/calendar":
    (collection / "events").mkdir(mode=0o700)
    (collection / "tasks").mkdir(mode=0o700)


def write_record(stream, record: dict) -> None:
  if stream is not None:
    stream.write(json.dumps(record, ensure_ascii=True) + "\n")


def scan(
  connection: sqlite3.Connection,
  meta: sqlite3.Row,
  source_fd: int,
  source: str,
  output: Path | None,
) -> dict:
  collections = connection.execute(COLLECTIONS, (source,)).fetchall()
  if not collections:
    raise ExportError("The selected source has no collections in this store.")
  collection_ids = {row["id"]: index for index, row in enumerate(collections, start=1)}
  counts = Counter()
  mappings = []
  if output:
    (output / "collections").mkdir(mode=0o700)
  with (
    os.fdopen(private_fd(output / "items.jsonl"), "w", encoding="utf-8")
    if output
    else nullcontext()
  ) as report:
    for collection in collections:
      number = collection_ids[collection["id"]]
      directory = Path(f"collections/{number:06d}")
      local_counts = Counter()
      if output:
        prepare_collection(output, directory, collection["kind"])
      if collection["kind"] == "message/rfc822":
        for name in ("open_round", "limited_coverage"):
          if collection[name]:
            local_counts[name] += 1
        if not collection["covered"]:
          local_counts["coverage_not_recorded"] += 1
      for item in connection.execute(ITEMS, (source, source, collection["id"])):
        local_counts["placements"] += 1
        path, issues = assess_item(source_fd, collection["kind"], item, directory, output)
        local_counts["exportable" if path else "skipped"] += 1
        local_counts.update(issues)
        record = {
          "collection": number,
          "seq": item["seq"],
          "path": path,
          "issues": issues,
        }
        if item["bound"] or item["retained_by_source"]:
          record["flags_known"] = bool(item["flags_known"])
          record["marks"] = item["marks"]
          record["keywords"] = item["keywords"]
        write_record(report, record)
      counts.update(local_counts)
      mappings.append(
        {
          "number": number,
          "id": collection["id"],
          "name": collection["name"],
          "kind": collection["kind"],
          "parent_id": collection["parent"],
          "directory": directory.as_posix(),
          "counts": dict(local_counts),
        }
      )

  with (
    os.fdopen(private_fd(output / "queue.jsonl"), "w", encoding="utf-8")
    if output
    else nullcontext()
  ) as report:
    for action in connection.execute(QUEUE, (source,)):
      counts[f"queue_{action['state']}"] += 1
      write_record(
        report,
        {
          "id": action["id"],
          "collection": collection_ids.get(action["collection"]),
          "target_collection": collection_ids.get(action["target_collection"]),
          "state": action["state"],
          "has_body": bool(action["has_body"]),
        },
      )

  summary = {
    "collections": len(collections),
    "counts": dict(counts),
    "result": "needs_attention"
    if any(
      count for key, count in counts.items() if key not in ("placements", "exportable")
    )
    else "complete",
  }
  if output:
    manifest = {
      "schema": 1,
      "store_id": meta["store_id"],
      "incarnation": meta["incarnation"],
      "format_version": meta["format_version"],
      "source": source,
      "collections": mappings,
      "summary": summary,
    }
    with os.fdopen(private_fd(output / "manifest.json"), "w", encoding="utf-8") as stream:
      json.dump(manifest, stream, ensure_ascii=True, indent=2)
      stream.write("\n")
  return summary


def output_path(requested: Path, store: Path) -> Path:
  parent = requested.parent.resolve(strict=True)
  info = parent.stat()
  if info.st_uid != os.getuid() or info.st_mode & 0o022:
    raise ExportError("Export parent must be user-owned and not writable by others.")
  destination = parent / requested.name
  if destination == store or store in destination.parents:
    raise ExportError("Export destination must be outside the store.")
  if destination.exists() or destination.is_symlink():
    raise ExportError("Export destination already exists.")
  return destination


def run(options) -> dict:
  requested = options.store.expanduser()
  if requested.is_symlink():
    raise ExportError("Store root must not be a symbolic link.")
  store = requested.resolve(strict=True)
  output = output_path(options.output.expanduser(), store) if options.output else None
  created = None
  try:
    with snapshot(store) as (connection, meta), open_directory(store) as source_fd:
      if output:
        output.mkdir(mode=0o700)
        created = output
      return scan(connection, meta, source_fd, options.source, output)
  except BaseException:
    if created is not None:
      shutil.rmtree(created)
    raise


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("operation", choices=("inspect", "export"))
  parser.add_argument("--store", required=True, type=Path, help="Quiescent Pimdir root")
  parser.add_argument("--source", required=True, help="Exact remote source ID")
  parser.add_argument("--output", type=Path, help="New private export directory")
  options = parser.parse_args(argv)
  if not options.source:
    parser.error("--source must not be empty")
  if (options.operation == "export") != (options.output is not None):
    parser.error("--output is required for export and forbidden for inspect")
  try:
    summary = run(options)
  except ExportError as error:
    print(str(error), file=sys.stderr)
    return 1
  except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, IndexError):
    print("Could not read the store or write the export safely.", file=sys.stderr)
    return 1
  print(json.dumps(summary, ensure_ascii=True, sort_keys=True))
  return 2 if summary["result"] == "needs_attention" else 0


if __name__ == "__main__":
  raise SystemExit(main())
