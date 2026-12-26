"""Synthetic store cases; optionally run against the pinned official SQL migration."""

import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest


try:
  from blake3 import blake3  # pyrefly: ignore[missing-import]
except ImportError:
  blake3 = None

if blake3 is not None:
  from scripts.export_pimdir import main


STAMP = "2026-01-01T00:00:00.000Z"
SOURCE = "selected-remote"
OTHER = "other-remote"
MAIL = (
  b"Subject: hello\r\nMessage-ID: <m@example.test>\r\nMIME-Version: 1.0\r\n"
  b"Content-Type: multipart/mixed; boundary=X\r\n\r\n"
  b"--X\r\nContent-Type: text/plain\r\n\r\nA message.\r\n"
  b"--X\r\nContent-Type: application/octet-stream\r\n"
  b"Content-Disposition: attachment; filename=sample.bin\r\n"
  b"Content-Transfer-Encoding: base64\r\n\r\nAAEC/w==\r\n--X--\r\n"
)
EVENT = (
  b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic test//EN\r\n"
  b"BEGIN:VEVENT\r\nUID:event\r\nDTSTAMP:20251231T090000Z\r\n"
  b"DTSTART:20260101T090000Z\r\nRRULE:FREQ=DAILY;COUNT=2\r\nEND:VEVENT\r\n"
  b"BEGIN:VEVENT\r\nUID:event\r\nDTSTAMP:20251231T090000Z\r\n"
  b"RECURRENCE-ID:20260102T090000Z\r\nDTSTART:20260102T100000Z\r\n"
  b"END:VEVENT\r\nEND:VCALENDAR\r\n"
)
TASK = (
  b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic test//EN\r\n"
  b"BEGIN:VTODO\r\nUID:task\r\nDTSTAMP:20251231T090000Z\r\n"
  b"END:VTODO\r\nEND:VCALENDAR\r\n"
)
CONTACT = (
  b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Person\r\nN:Person;;;;\r\nUID:contact\r\nEND:VCARD\r\n"
)

# Only columns relevant to the extraction. Set PIMDIR_STORAGE_SCHEMA to the actual
# storage-v1.0.0 migrations/storage/0001_init.sql for a normative-schema test.
TEST_SCHEMA = """
CREATE TABLE store_meta (
  id INTEGER PRIMARY KEY, format TEXT, format_version TEXT, version INTEGER,
  read_version INTEGER, produce_version INTEGER, hash_algo TEXT,
  store_id TEXT, incarnation INTEGER, created_at TEXT, derivation INTEGER
);
CREATE TABLE collections (
  id TEXT PRIMARY KEY, account TEXT, name TEXT, kind TEXT, parent TEXT
);
CREATE TABLE sources (
  collection TEXT, source TEXT, checkpoint BLOB, covered_at TEXT, covered_since TEXT,
  covered_until TEXT, round_started_at TEXT, PRIMARY KEY(collection, source)
);
CREATE TABLE objects (id INTEGER PRIMARY KEY, hash TEXT UNIQUE, size INTEGER);
CREATE TABLE items (
  id INTEGER PRIMARY KEY, collection TEXT, link_id TEXT, seq INTEGER, level INTEGER,
  flags_known INTEGER DEFAULT 0, marks INTEGER DEFAULT 0, keywords TEXT DEFAULT '',
  object INTEGER, deleted INTEGER DEFAULT 0, retained_at TEXT, retained_by TEXT,
  conflicted INTEGER DEFAULT 0, conflict_object INTEGER
);
CREATE TABLE bindings (
  item INTEGER, collection TEXT, source TEXT, handle TEXT, base_present INTEGER,
  base_object INTEGER, base_flags_known INTEGER DEFAULT 0, base_marks INTEGER DEFAULT 0,
  base_keywords TEXT DEFAULT '', conflicted INTEGER DEFAULT 0, conflict_object INTEGER,
  owes INTEGER DEFAULT 0, refusal TEXT, PRIMARY KEY(item, source)
);
CREATE TABLE summary (item INTEGER PRIMARY KEY, component TEXT, title TEXT);
CREATE TABLE queue (
  id INTEGER PRIMARY KEY, collection TEXT, target_collection TEXT,
  action TEXT, created_at TEXT, producer TEXT, payload TEXT, object INTEGER, error TEXT
);
"""


def digest(body: bytes) -> str:
  assert blake3 is not None
  return base64.b32encode(blake3(body).digest()).decode().lower().rstrip("=")


@unittest.skipIf(blake3 is None, "Run with the standalone script's blake3 dependency")
class PimdirExportTest(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name).resolve()
    self.store = self.root / "store"
    self.store.mkdir(mode=0o700)
    self.database = self.store / "pimdir.db"
    self.store.joinpath("objects").mkdir(mode=0o700)
    self.output = self.root / "result"
    self.db = sqlite3.connect(self.database)
    self.addCleanup(self.db.close)
    self.database.chmod(0o600)
    schema_file = os.environ.get("PIMDIR_STORAGE_SCHEMA")
    self.db.executescript(Path(schema_file).read_text() if schema_file else TEST_SCHEMA)
    self.db.execute("PRAGMA user_version=1")
    self.db.execute("PRAGMA foreign_keys=ON")
    self.db.execute(
      """
      INSERT INTO store_meta
      (id, format, format_version, version, read_version, produce_version, hash_algo,
       store_id, incarnation, created_at, derivation)
      VALUES (1, 'pimdir', 'storage-v1', 1, 1, 1, 'blake3', ?, 1, ?, 1)
      """,
      ("a" * 32, STAMP),
    )
    self.db.commit()

  def collection(self, identifier, kind, source=SOURCE):
    self.db.execute(
      "INSERT INTO collections(id, name, kind, account) VALUES (?, ?, ?, ?)",
      (identifier, "../private/" + identifier, kind, "secret-account"),
    )
    self.db.execute(
      """
      INSERT INTO sources(collection, source, checkpoint, covered_at) VALUES (?, ?, ?, ?)
      """,
      (identifier, source, b"secret-checkpoint", STAMP),
    )

  def object(self, body, *, missing=False, corrupt=False):
    object_hash = digest(body)
    self.db.execute(
      "INSERT OR IGNORE INTO objects(hash, size) VALUES (?, ?)",
      (object_hash, len(body)),
    )
    identifier = self.db.execute(
      "SELECT id FROM objects WHERE hash=?", (object_hash,)
    ).fetchone()[0]
    if not missing:
      shard = self.store / "objects" / object_hash[:2]
      shard.mkdir(mode=0o700, exist_ok=True)
      blob = shard / object_hash
      blob.write_bytes(b"X" * len(body) if corrupt else body)
      blob.chmod(0o600)
    return identifier

  def item(  # noqa: PLR0913 - synthetic fixture varying item and binding states
    self,
    seq,
    collection,
    object_id,
    component,
    *,
    source=SOURCE,
    marks=0,
    deleted=0,
    conflict=0,
    remote_conflict=0,
    base_present=1,
  ):
    item = self.db.execute(
      """
      INSERT INTO items
      (collection, link_id, seq, level, object, flags_known, marks, deleted, conflicted)
      VALUES (?, ?, ?, 2, ?, 1, ?, ?, ?)
      """,
      (collection, f"item-{seq}", seq, object_id, marks, deleted, conflict),
    ).lastrowid
    self.db.execute(
      "INSERT INTO summary(item, component, title) VALUES (?, ?, 'private title')",
      (item, component),
    )
    if source:
      self.db.execute(
        """
        INSERT INTO bindings
        (item, collection, source, handle, base_present, base_object, base_flags_known,
         base_marks, conflicted)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
          item,
          collection,
          source,
          str(seq),
          base_present,
          object_id if base_present else None,
          base_present,
          marks if base_present else 0,
          remote_conflict,
        ),
      )
    return item

  def queue(self, collection, *, error=None):
    self.db.execute(
      """
      INSERT INTO queue(collection, action, producer, payload, created_at, error)
      VALUES (?, 'add', 'secret-producer', 'secret-payload', ?, ?)
      """,
      (collection, STAMP, error),
    )

  def invoke(self, operation="export", source=SOURCE, store=None, output=None):
    self.db.commit()
    arguments = [operation, "--store", str(store or self.store), "--source", source]
    if operation == "export":
      arguments += ["--output", str(output or self.output)]
    with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
      code = main(arguments)
    return code, stdout.getvalue(), stderr.getvalue()

  def records(self):
    return [
      json.loads(line) for line in (self.output / "items.jsonl").read_text().splitlines()
    ]

  def test_clean_export_preserves_bytes_mappings_and_permissions(self):
    self.collection("../mail", "message/rfc822")
    self.collection("calendar", "text/calendar")
    self.collection("contact", "text/vcard")
    self.collection("unselected", "message/rfc822", OTHER)
    self.item(1, "../mail", self.object(MAIL), "mail", marks=7)
    self.item(2, "calendar", self.object(EVENT), "event")
    self.item(3, "calendar", self.object(TASK), "task")
    self.item(4, "contact", self.object(CONTACT), "contact")
    self.item(5, "unselected", self.object(b"outside"), "mail", source=OTHER)
    self.db.commit()
    before = {
      p.relative_to(self.store): p.read_bytes()
      for p in self.store.rglob("*")
      if p.is_file()
    }
    code, stdout, stderr = self.invoke("inspect")
    self.assertEqual((code, stderr), (0, ""))
    self.assertFalse(self.output.exists())
    self.assertEqual(json.loads(stdout)["counts"]["exportable"], 4)
    self.assertEqual(self.invoke(), (0, stdout, ""))
    manifest = json.loads((self.output / "manifest.json").read_text())
    self.assertEqual(manifest["source"], SOURCE)
    self.assertEqual(
      [c["id"] for c in manifest["collections"]], ["../mail", "calendar", "contact"]
    )
    for record, original in zip(self.records(), (MAIL, EVENT, TASK, CONTACT), strict=True):
      self.assertEqual((self.output / record["path"]).read_bytes(), original)
    self.assertTrue(self.records()[0]["path"].endswith(".eml:2,FRS"))
    self.assertIn("/events/", self.records()[1]["path"])
    self.assertIn("/tasks/", self.records()[2]["path"])
    self.assertIn("/contacts/", self.records()[3]["path"])
    for path in [self.output, *self.output.rglob("*")]:
      self.assertEqual(path.stat().st_mode & 0o077, 0)
    for path in self.output.glob("*.json*"):
      self.assertNotIn("secret-", path.read_text())
      self.assertNotIn("private title", path.read_text())
    self.assertEqual(
      before,
      {
        p.relative_to(self.store): p.read_bytes()
        for p in self.store.rglob("*")
        if p.is_file()
      },
    )

  def test_same_item_in_multiple_collections_preserves_each_placement(self):
    self.collection("inbox", "message/rfc822")
    self.collection("archive", "message/rfc822")
    body = self.object(MAIL)
    item = self.item(1, "inbox", body, "mail")
    self.item(1, "archive", body, "mail")
    self.db.execute("UPDATE items SET flags_known=0 WHERE id=?", (item,))
    self.db.execute("UPDATE bindings SET base_flags_known=0 WHERE item=?", (item,))
    code, stdout, stderr = self.invoke()
    self.assertEqual((code, stderr), (0, ""))
    self.assertEqual(json.loads(stdout)["counts"]["exportable"], 2)
    records = self.records()
    paths = [record["path"] for record in records]
    self.assertEqual(len(set(paths)), 2)
    self.assertIn("/cur/", paths[0])
    self.assertIn("/new/", paths[1])
    self.assertFalse(records[1]["flags_known"])
    for path in paths:
      self.assertEqual((self.output / path).read_bytes(), MAIL)

  def test_partial_export_reports_gaps_and_does_not_copy_unselected_items(self):
    self.collection("mail", "message/rfc822")
    self.collection("files", "application/octet-stream")
    self.collection("calendar", "text/calendar")
    self.db.execute("INSERT INTO sources(collection, source) VALUES('mail', ?)", (OTHER,))
    self.item(1, "mail", None, "mail")
    self.item(2, "mail", self.object(b"missing", missing=True), "mail")
    self.item(3, "mail", self.object(b"corrupt", corrupt=True), "mail")
    self.item(4, "mail", self.object(b"conflict"), "mail", conflict=1)
    self.item(5, "mail", self.object(b"remote conflict"), "mail", remote_conflict=1)
    self.item(6, "mail", self.object(b"deleted"), "mail", deleted=1)
    self.item(7, "mail", self.object(b"other source"), "mail", source=OTHER)
    self.item(8, "mail", self.object(MAIL), "mail", base_present=0)
    self.item(9, "files", self.object(b"file"), "file")
    self.item(10, "calendar", self.object(b"journal"), "journal")
    retained = self.item(
      11, "mail", self.object(b"retained"), "mail", source=None, deleted=1
    )
    self.db.execute(
      "UPDATE items SET retained_at=?, retained_by=? WHERE id=?", (STAMP, SOURCE, retained)
    )
    self.queue("mail")
    self.queue("mail", error="private refusal")
    self.queue("mail", error="unconfirmed: private outcome")
    result, stdout, stderr = self.invoke()
    self.assertEqual((result, stderr), (2, ""))
    counts = json.loads(stdout)["counts"]
    self.assertEqual(counts["exportable"], 1)
    for issue in (
      "missing_body",
      "missing_blob",
      "corrupt_blob",
      "shared_conflict",
      "binding_conflict",
      "tombstone",
      "retained",
      "not_bound_to_source",
      "pending_create",
      "queue_pending",
      "queue_parked",
      "queue_unconfirmed",
    ):
      self.assertEqual(counts[issue], 1, issue)
    self.assertEqual(counts["unsupported_item"], 2)
    paths = [r["path"] for r in self.records() if r["path"]]
    self.assertEqual(len(paths), 1)
    self.assertEqual((self.output / paths[0]).read_bytes(), MAIL)
    self.assertNotIn("private", stdout + stderr)
    self.assertNotIn("secret", (self.output / "queue.jsonl").read_text())

  def test_rejects_linked_blob_and_shard(self):
    self.collection("mail", "message/rfc822")
    body = b"linked blob"
    object_id = self.object(body)
    blob = self.store / "objects" / digest(body)[:2] / digest(body)
    outside = self.root / "outside"
    blob.rename(outside)
    blob.symlink_to(outside)
    self.item(1, "mail", object_id, "mail")
    other = b"linked shard"
    other_id = self.object(other)
    shard = self.store / "objects" / digest(other)[:2]
    moved = self.root / "other-shard"
    shard.rename(moved)
    shard.symlink_to(moved)
    self.item(2, "mail", other_id, "mail")
    code, stdout, _ = self.invoke()
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(stdout)["counts"]["unsafe_blob_path"], 2)
    self.assertFalse(any(r["path"] for r in self.records()))
    self.assertEqual(outside.read_bytes(), body)

  def test_refuses_active_wal_without_creating_or_changing_sidecars(self):
    self.db.commit()
    self.db.execute("PRAGMA journal_mode=WAL")
    self.collection("mail", "message/rfc822")
    self.db.commit()
    journal = self.store / "pimdir.db-wal"
    shared = self.store / "pimdir.db-shm"
    for sidecar in (journal, shared):
      sidecar.chmod(0o600)
    before = (journal.read_bytes(), shared.read_bytes())
    result, _, stderr = self.invoke()
    self.assertEqual(result, 1)
    self.assertIn("checkpointed", stderr)
    self.assertFalse(self.output.exists())
    self.assertEqual((journal.read_bytes(), shared.read_bytes()), before)

  def test_refuses_unsafe_source_or_destination_paths(self):
    self.collection("mail", "message/rfc822")
    self.assertEqual(self.invoke(output=self.store / "result")[0], 1)
    self.assertFalse((self.store / "result").exists())
    linked = self.root / "linked-store"
    linked.symlink_to(self.store, target_is_directory=True)
    self.assertEqual(self.invoke(store=linked)[0], 1)
    self.assertFalse(self.output.exists())
    self.output.mkdir()
    sentinel = self.output / "sentinel"
    sentinel.write_bytes(b"keep")
    self.assertEqual(self.invoke()[0], 1)
    self.assertEqual(sentinel.read_bytes(), b"keep")
    self.database.chmod(0o644)
    self.assertEqual(self.invoke("inspect")[0], 1)

  def test_rejects_object_path_in_database(self):
    self.collection("mail", "message/rfc822")
    object_id = self.object(b"private")
    self.db.execute("PRAGMA ignore_check_constraints=ON")
    self.db.execute("UPDATE objects SET hash='../outside' WHERE id=?", (object_id,))
    self.item(1, "mail", object_id, "mail")
    result, stdout, stderr = self.invoke()
    self.assertEqual((result, stderr), (2, ""))
    self.assertEqual(json.loads(stdout)["counts"]["invalid_object_hash"], 1)
    self.assertFalse(self.records()[0]["path"])

  def test_rejects_draft_incompatible_version_and_unknown_source(self):
    self.collection("mail", "message/rfc822")
    self.assertEqual(self.invoke(source="unknown")[0], 1)
    self.assertFalse(self.output.exists())
    self.db.execute("UPDATE store_meta SET format_version='storage-draft-19'")
    self.assertEqual(self.invoke()[0], 1)
    self.assertFalse(self.output.exists())
    self.db.execute(
      "UPDATE store_meta SET format_version='storage-v2', version=2, read_version=2"
    )
    self.db.execute("PRAGMA user_version=2")
    self.assertEqual(self.invoke()[0], 1)
    self.assertFalse(self.output.exists())
    self.db.execute("UPDATE store_meta SET read_version=1")
    self.assertEqual(self.invoke()[0], 0)
    self.assertTrue(self.output.exists())


if __name__ == "__main__":
  unittest.main()
