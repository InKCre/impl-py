"""Local archive parsing and graph round trips."""

from email.message import EmailMessage
from io import BytesIO
import json
import mailbox
from uuid import uuid4
from typing import cast

import pytest
from PIL import Image

from app.business.info_base.storage import StorageManager, WritableStorage
from app.business.source import SourceManager
from app.persistence.source.uow import source_uow
from app.schemas.info_base.block import BlockForm
from inkcre_core.business.info_base.files import read_file, resolve_file
from extensions.mail.archive import ArchiveInput, parse_archive_message, read_archive
from extensions.mail import import_archive as archive_import
from extensions.mail import archive_original
from extensions.mail.archive_original import ORIGINAL_ORIGIN_PREFIX, read_archive_original
from extensions.mail.export_archive import export_archive
from extensions.mail.import_archive import (
  ARCHIVE_SOURCE_TYPE,
  apply_archive_message,
  import_archive,
  register_archive_source,
)
from extensions.mail.reconcile import (
  EMAIL_RESOLVER,
  MAILBOX_RESOLVER,
  MIME_PART_RESOLVER,
  MailGraphReconciler,
)
from extensions.mail.resolver import EmailResolver, MailMimePartResolver
from extensions.mail.schema import (
  CanonicalEmail,
  CanonicalMailbox,
  MailboxFact,
  MessageFact,
  SolvedEmail,
)


def _image() -> bytes:
  stream = BytesIO()
  Image.new("RGB", (2, 2), "red").save(stream, "PNG")
  return stream.getvalue()


def _message(identifier: str) -> bytes:
  message = EmailMessage()
  message["From"] = "Sender <sender@example.org>"
  message["To"] = "Receiver <receiver@example.org>"
  message["Subject"] = "邮件归档"
  message["Date"] = "Wed, 23 Dec 2026 18:00:00 +0800"
  message["Message-ID"] = f"<{identifier}@example.org>"
  message["In-Reply-To"] = f"<parent-{identifier}@example.org>"
  message["References"] = f"<parent-{identifier}@example.org>"
  message["List-ID"] = "Weekly Dispatch <weekly.example.org>"
  message.set_content("Plain body 中文")
  message.add_alternative('<p>HTML body <img src="cid:logo"></p>', subtype="html")
  html_part = cast(EmailMessage, message.get_body(preferencelist=("html",)))
  html_part.add_related(_image(), maintype="image", subtype="png", cid="<logo>")
  message.add_attachment(
    b"attachment\x00\xff",
    maintype="application",
    subtype="octet-stream",
    filename="文件.bin",
  )
  return message.as_bytes()


def test_parse_archive_message():
  raw = _message("one")
  parsed = parse_archive_message(ArchiveInput("message.eml", raw))
  assert parsed.raw == raw
  assert parsed.fact.root.subject == "邮件归档"
  assert parsed.fact.root.message_id == "one@example.org"
  assert parsed.fact.root.authored_at is not None
  assert {p.address for p in parsed.fact.participants} == {
    "sender@example.org",
    "receiver@example.org",
  }
  assert parsed.fact.in_reply_to == ("parent-one@example.org",)
  assert parsed.fact.mailing_list is not None
  assert parsed.fact.mailing_list.list_id == "weekly.example.org"
  assert {body.media_type for body in parsed.fact.bodies} == {"text/plain", "text/html"}
  assert any("中文" in body.content for body in parsed.fact.bodies)
  assert all(body.alternative_groups == ("1",) for body in parsed.fact.bodies)
  assert {part.metadata.filename for part in parsed.fact.mime_parts} == {None, "文件.bin"}
  assert {part.role for part in parsed.fact.mime_parts} == {"inline", "attachment"}
  assert set(parsed.attachments.values()) == {_image(), b"attachment\x00\xff"}
  assert not parsed.warnings


def test_archive_formats_and_diagnostics(tmp_path, async_runner, capsys):
  raw = _message("one")
  eml = tmp_path / "message.eml"
  eml.write_bytes(raw)
  assert next(read_archive(eml, "auto")).raw == raw

  folder = tmp_path / "maildir"
  (folder / "cur").mkdir(parents=True)
  (folder / "new").mkdir()
  (folder / "tmp").mkdir()
  (folder / "cur" / "current:2,RS").write_bytes(raw)
  (folder / "new" / "bad").write_bytes(b"this is not a message")
  (folder / "tmp" / "incomplete").write_bytes(raw)
  records = list(read_archive(folder, "auto"))
  assert len(records) == 2
  assert records[1].flags == ("\\Answered", "\\Seen")
  assert (
    async_runner.run(
      import_archive(
        folder, format_="auto", archive="demo", mailbox="Imported", apply=False
      )
    )
    == 1
  )
  records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
  assert records[-1]["counts"] == {"error": 1, "parsed": 1}
  assert records[0]["location"] == "new/bad"
  assert records[0]["status"] == "error"

  mbox = tmp_path / "export.mbox"
  box = mailbox.mbox(mbox)
  try:
    box.add(raw)
    box.add(_message("two"))
  finally:
    box.close()
  assert [
    parse_archive_message(item).fact.root.message_id for item in read_archive(mbox, "auto")
  ] == ["one@example.org", "two@example.org"]
  with mbox.open("ab") as stream:
    stream.write(
      b"From example Fri Dec 25 12:00:00 2026\nSubject: Escape\n\n>From quoted\n"
    )
  assert (
    next(
      parse_archive_message(item).fact.bodies[0].content
      for item in read_archive(mbox, "mbox")
      if item.location.endswith("#3")
    )
    == "From quoted\n"
  )


def test_maildir_refuses_symbolic_link_folders_and_files(tmp_path, async_runner, capsys):
  raw = _message("outside")
  outside = tmp_path / "outside"
  outside.mkdir()
  secret = outside / "unrelated.eml"
  secret.write_bytes(raw)
  folder = tmp_path / "maildir"
  (folder / "new").mkdir(parents=True)
  (folder / "cur").symlink_to(outside, target_is_directory=True)
  (folder / "new" / "linked").symlink_to(secret)
  (folder / "new" / ".hidden-link").symlink_to(secret)
  (folder / "new" / "allowed").write_bytes(raw)

  assert (
    async_runner.run(
      import_archive(
        folder, format_="maildir", archive="demo", mailbox="Inbox", apply=False
      )
    )
    == 1
  )
  records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
  assert records[-1]["counts"] == {"error": 3, "parsed": 1}
  errors = {
    record["location"]: record["error"] for record in records if record["status"] == "error"
  }
  assert set(errors) == {"new/linked", "new/.hidden-link", "cur"}
  assert all("symbolic" in message.lower() for message in errors.values())
  assert not any(record.get("location") == "cur/unrelated.eml" for record in records)


def test_preview_error_diagnostics_omit_private_message(
  monkeypatch, tmp_path, async_runner, capsys
):
  path = tmp_path / "message.eml"
  path.write_bytes(_message("demo"))

  def parse_failure(item):
    raise ValueError("PRIVATE-MESSAGE-BODY")

  monkeypatch.setattr(archive_import, "parse_archive_message", parse_failure)
  assert (
    async_runner.run(
      import_archive(path, format_="eml", archive="demo", mailbox="Inbox", apply=False)
    )
    == 1
  )
  output = capsys.readouterr().out
  assert "PRIVATE-MESSAGE-BODY" not in output
  records = [json.loads(line) for line in output.splitlines()]
  assert records[0]["location"] == "message.eml"
  assert records[0]["stage"] == "parse"
  assert records[0]["error"] == "Cannot parse message (ValueError)"


def test_malformed_mime_is_reported():
  raw = (
    b"Subject: Broken\n"
    b"MIME-Version: 1.0\n"
    b"Content-Type: application/octet-stream\n"
    b"Content-Transfer-Encoding: base64\n\n"
    b"!not valid base64!"
  )
  with pytest.raises(ValueError, match="Malformed MIME"):
    parse_archive_message(ArchiveInput("broken.eml", raw))


@pytest.mark.database
def test_archive_graph_and_repeat_import(async_runner):
  identifier = uuid4().hex
  raw = _message(identifier)
  parsed = parse_archive_message(ArchiveInput("message.eml", raw, flags=("\\Seen",)))

  async def round_trip():
    await register_archive_source()
    result = await apply_archive_message(parsed, archive=identifier, mailbox="Inbox")
    assert result.created
    email_id = result.email_id
    replay = await apply_archive_message(parsed, archive=identifier, mailbox="Inbox")
    assert (
      not replay.created
      and replay.email_id == email_id
      and replay.original_id == result.original_id
    )
    async with source_uow() as uow:
      sources, _ = await uow.sources.list_sources(limit=None, cursor=None)
      source = next(
        item
        for item in sources
        if item.type == ARCHIVE_SOURCE_TYPE and item.config.get("name") == identifier
      )
      assert source.state == {}
      assert source.block is not None
      managed = await uow.graph.relations.get_outgoing_blocks((source.block,), "manages")
      assert len(managed) == 1
      box = managed[0][1]
      assert box.resolver == MAILBOX_RESOLVER
      assert box.id
      occurrences = await uow.graph.relations.get(box.id, include_in=False)
      assert len(occurrences) == 1
      assert json.loads(occurrences[0].content) == {
        "type": "contains",
        "archive_sha256": parsed.fact.archive_sha256,
        "flags": [{"name": "\\Seen", "description": "The message has been read."}],
      }
      root = await uow.graph.blocks.get(email_id)
      assert root is not None and root.resolver == EMAIL_RESOLVER
      solved = cast(
        SolvedEmail, await EmailResolver(root).get_solved_content(materialize_missing=False)
      )
      assert len(solved.bodies) == 2 and len(solved.mime_parts) == 2
      assert len(solved.mailboxes) == 1 and len(solved.parents) == 1
      content = []
      for part in solved.mime_parts:
        assert part.block.resolver == MIME_PART_RESOLVER
        materialized = await MailMimePartResolver(part.block).get_solved_content()
        assert materialized.content is not None
        child = materialized.content.block
        storage = await StorageManager.get_storage_async(child.storage)
        content.append(await storage.get_raw_content(child.content))
      assert set(content) == {_image(), b"attachment\x00\xff"}
      assert await EmailResolver(root).get_text(context="lexical") == "邮件归档"
      reading_text = await EmailResolver(root).get_text()
      assert "Plain body" in reading_text or "HTML body" in reading_text
      assert "Mime-Version:" not in reading_text and "Content-Type:" not in reading_text
      file = await resolve_file(uow.graph, email_id)
      assert file.id == result.original_id and file.resolver == "core.file.v1"
      assert file.file_metadata is not None
      assert file.file_metadata.media_type == "message/rfc822"
      assert await read_file(uow.graph, file) == raw
      components = await uow.graph.relations.get(email_id, include_in=False)
      assert len(components) == 9

    # Moving the exact bytes to another archive mailbox reuses the Email and its
    # attachments, while the membership flags belong to each mailbox.
    moved = parse_archive_message(ArchiveInput("current:2,F", raw, flags=("\\Flagged",)))
    moved_result = await apply_archive_message(moved, archive=identifier, mailbox="Saved")
    assert not moved_result.created and moved_result.email_id == email_id
    assert moved_result.original_id == result.original_id
    async with source_uow() as uow:
      memberships = await uow.graph.relations.get(email_id, include_out=False)
      flags = {
        json.loads(edge.content)["flags"][0]["name"]
        for edge in memberships
        if '"type":"contains"' in edge.content
      }
      assert flags == {"\\Seen", "\\Flagged"}

    # Distinct bytes with the same Message-ID are not silently merged.
    other = parse_archive_message(
      ArchiveInput("other.eml", raw.replace(b"Plain body", b"Other body"))
    )
    other_result = await apply_archive_message(other, archive=identifier, mailbox="Inbox")
    assert other_result.created and other_result.email_id != email_id
    assert other_result.original_id != result.original_id

    separate_archive = await apply_archive_message(
      parsed, archive=uuid4().hex, mailbox="Inbox"
    )
    assert separate_archive.created and separate_archive.email_id != email_id
    assert separate_archive.original_id == result.original_id

  async_runner.run(round_trip())


@pytest.mark.database
def test_archive_apply_keeps_successes_and_rolls_back_failed_message(
  async_runner, monkeypatch, tmp_path, capsys
):
  archive_name = uuid4().hex
  good = uuid4().hex
  failed = uuid4().hex
  folder = tmp_path / "maildir"
  (folder / "cur").mkdir(parents=True)
  (folder / "new").mkdir()
  (folder / "new" / "1-failed").write_bytes(_message(failed))
  (folder / "new" / "2-good").write_bytes(_message(good))
  resolve = archive_import.resolve_writable_storage_async
  attempted = 0

  async def fail_second_write(source, uow):
    nonlocal attempted
    attempted += 1
    if attempted == 2:
      raise OSError("fixture Storage unavailable: PRIVATE-DATABASE-CREDENTIAL")
    return await resolve(source, uow)

  monkeypatch.setattr(archive_import, "resolve_writable_storage_async", fail_second_write)

  async def journey():
    assert (
      await import_archive(
        folder, format_="maildir", archive=archive_name, mailbox="Imported", apply=True
      )
      == 1
    )
    output = capsys.readouterr().out
    assert "PRIVATE-DATABASE-CREDENTIAL" not in output
    records = [json.loads(line) for line in output.splitlines()]
    assert records[0]["stage"] == "persist"
    assert records[0]["error"] == "Cannot save email (OSError)"
    assert records[-1]["counts"] == {"error": 1, "imported": 1}
    async with source_uow() as uow:
      assert not await uow.graph.blocks.find_json_field(
        EMAIL_RESOLVER, "message_id", f"{failed}@example.org"
      )
      assert (
        len(
          await uow.graph.blocks.find_json_field(
            EMAIL_RESOLVER, "message_id", f"{good}@example.org"
          )
        )
        == 1
      )
    assert (
      await import_archive(
        folder, format_="maildir", archive=archive_name, mailbox="Imported", apply=True
      )
      == 0
    )
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1]["counts"] == {"imported": 1, "existing": 1}

  async_runner.run(journey())


@pytest.mark.database
def test_export_maildir_exact_bytes_and_refuses_ineligible_selection(
  async_runner, tmp_path, capsys
):
  identifier = uuid4().hex
  raw = _message(identifier)
  parsed = parse_archive_message(
    ArchiveInput("message.eml", raw, flags=("\\Seen", "\\Flagged"))
  )
  output = tmp_path / "export"
  incomplete = tmp_path / "incomplete"
  nonarchive = tmp_path / "nonarchive"

  async def journey():
    await register_archive_source()
    imported = await apply_archive_message(parsed, archive=identifier, mailbox="Archive")
    assert (await read_archive_original(imported.email_id)).raw == raw
    async with source_uow() as uow:
      # This is a real IMAP graph occurrence, without archive provenance.
      anchor = await uow.graph.blocks.create(
        BlockForm(resolver="core.text.v1", content="IMAP fixture")
      )
      reconciler = MailGraphReconciler(uow, anchor)
      box = await reconciler.ensure_mailbox(
        MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=1)
      )
      live = await reconciler.reconcile_message(
        box, MessageFact(uid=1, uid_validity=1, root=CanonicalEmail(subject="Live"))
      )
      assert live.id is not None
      live_id = live.id

    assert await export_archive(nonarchive, [imported.email_id, live_id]) == 1
    assert not nonarchive.exists()
    error = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert error["block"] == live_id and "no offline archive" in error["error"]

    assert await export_archive(output, [imported.email_id, imported.email_id]) == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1]["exported"] == 1
    exported = list(read_archive(output, "maildir"))
    assert len(exported) == 1 and exported[0].raw == raw
    assert exported[0].flags == ("\\Flagged", "\\Seen")
    assert set(child.name for child in output.iterdir()) == {"cur", "new", "tmp"}
    assert (output / exported[0].location).stat().st_mode & 0o777 == 0o600

    # An existing Maildir must not be replaced or merged.
    assert await export_archive(output, [imported.email_id]) == 1
    assert list(read_archive(output, "maildir"))[0].raw == raw
    capsys.readouterr()

    # Alter stored bytes and prove the exporter fails even if metadata exists.
    async with source_uow() as uow:
      original = await uow.graph.blocks.get(imported.original_id)
      assert original is not None and original.storage is not None
      storage = StorageManager.from_record(await uow.graph.storage.get(original.storage))
      assert isinstance(storage, WritableStorage)
      await storage.update_content(original.storage_pointer, b"tampered", uow.graph.storage)
    assert await export_archive(incomplete, [imported.email_id]) == 1
    error = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert "do not match the archive digest" in error["error"]
    assert not incomplete.exists()

  async_runner.run(journey())


@pytest.mark.database
def test_export_refuses_legacy_archive_without_original_and_replay_recovers(
  async_runner, tmp_path, capsys
):
  identifier = uuid4().hex
  raw = f"Subject: Legacy\nMessage-ID: <{identifier}@example.org>\n\nLegacy body\n".encode()
  parsed = parse_archive_message(ArchiveInput("legacy.eml", raw))
  output = tmp_path / "legacy"

  async def journey():
    await register_archive_source()
    source = await SourceManager.create(
      ARCHIVE_SOURCE_TYPE, config={"name": identifier}, nickname=identifier
    )
    # Simulate a successful import from the earlier archive implementation.
    async with source_uow() as uow:
      reconciler = await MailGraphReconciler.for_source(uow, source)
      box = await reconciler.ensure_mailbox_anchor(CanonicalMailbox(name="Archive"))
      email, _ = await reconciler.reconcile_archive_message(box, parsed.fact)
      assert email.id is not None
      email_id = email.id
    assert await export_archive(output, [email_id]) == 1
    error = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert "no saved original EML" in error["error"]
    assert not output.exists()

    recovered = await apply_archive_message(parsed, archive=identifier, mailbox="Archive")
    assert not recovered.created and recovered.email_id == email_id
    assert await export_archive(output, [email_id]) == 0
    assert next(read_archive(output, "maildir")).raw == raw

  async_runner.run(journey())


@pytest.mark.database
def test_original_write_failure_rolls_back_archive_message(async_runner, monkeypatch):
  identifier = uuid4().hex
  parsed = parse_archive_message(ArchiveInput("message.eml", _message(identifier)))

  async def fail_original_write(source, uow):
    raise OSError("fixture Original Storage unavailable")

  monkeypatch.setattr(
    archive_original, "resolve_writable_storage_async", fail_original_write
  )

  async def journey():
    await register_archive_source()
    with pytest.raises(OSError, match="Original Storage"):
      await apply_archive_message(parsed, archive=identifier, mailbox="Archive")
    async with source_uow() as uow:
      assert not await uow.graph.blocks.find_json_field(
        EMAIL_RESOLVER, "message_id", f"{identifier}@example.org"
      )
      assert not await uow.graph.blocks.get_by_file_origin(
        ORIGINAL_ORIGIN_PREFIX + parsed.fact.archive_sha256
      )

  async_runner.run(journey())
