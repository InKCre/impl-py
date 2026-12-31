"""J1–J3: real IMAP -> Job -> graph -> Resolver/Storage acceptance."""

from __future__ import annotations

import collections.abc
from contextlib import ExitStack
import datetime
import json
import os
import shutil
from pathlib import Path

import pytest
import sqlmodel

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.source import (
  SOURCE_BACKFILL_JOB_TYPE,
  SOURCE_COLLECT_JOB_TYPE,
  SourceManager,
)
from tests.jobs import run_source_job
from tests.database import TestSession, extension_config, read_block, read_relations
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.storage import StorageBlobModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from inkcre_core.schemas.source import SourceModel
from extensions.mail.adapter import IMAPAdapter, MailAdapterError
from extensions.mail.drafts import PrepareDraft, SaveDraft, prepare_draft, save_draft
from extensions.mail.reconcile import (
  EMAIL_ADDRESS_RESOLVER,
  EMAIL_RESOLVER,
  MAILBOX_RESOLVER,
  MIME_PART_RESOLVER,
)
from extensions.mail.resolver import MailMaterializationUnavailable, MailMimePartResolver
from extensions.mail.schema import (
  CanonicalEmail,
  CanonicalMailbox,
  ContainsRelation,
  CanonicalMimePart,
  MailboxFact,
  MailSourceConfig,
  MailSourceState,
  SolvedEmail,
  SolvedMimePart,
)

from .imap_harness import DovecotHarness


pytestmark = [pytest.mark.acceptance, pytest.mark.usefixtures("job_execution")]

CORPUS = Path(__file__).parent / "corpus"
UTC = datetime.timezone.utc


@pytest.fixture(autouse=True)
def exclude_mailbox(disposable_database: str):
  # Verify the actual database before the source fixture can clear any records.
  if "mail_acceptance" not in disposable_database:
    pytest.skip("run pdm run test:mail for an isolated mail_acceptance database")

  with ExitStack() as changes:

    def exclude(name: str) -> None:
      config = {"default_excluded_mailboxes": {"names": [name], "special_uses": []}}
      changes.enter_context(extension_config("inkcre/mail", config))

    exclude("Excluded")
    yield exclude


@pytest.fixture
def dovecot(tmp_path) -> collections.abc.Iterator[DovecotHarness]:
  root = os.getenv("INKCRE_DOVECOT_ACCEPTANCE_ROOT")
  binary = Path(root) / "install/sbin/dovecot" if root else shutil.which("dovecot")
  if not binary or not Path(binary).is_file():
    pytest.fail(
      "Install Dovecot 2.4 on PATH or set INKCRE_DOVECOT_ACCEPTANCE_ROOT "
      "to the directory containing install/sbin/dovecot"
    )
  work_root = Path(os.getenv("INKCRE_ACCEPTANCE_WORK_ROOT", str(tmp_path)))
  with DovecotHarness(Path(binary), work_root).running() as harness:
    assert {"UIDPLUS", "CONDSTORE", "QRESYNC"} <= harness.capabilities()
    yield harness


def _email(message_id: str) -> BlockModel | None:
  with TestSession() as db:
    matches = [
      block
      for block in db.exec(
        sqlmodel.select(BlockModel).where(BlockModel.resolver == EMAIL_RESOLVER)
      ).all()
      if CanonicalEmail.model_validate_json(block.content).message_id == message_id
    ]
  assert len(matches) <= 1
  return matches[0] if matches else None


def _mailbox(name: str) -> BlockModel | None:
  with TestSession() as db:
    matches = [
      block
      for block in db.exec(
        sqlmodel.select(BlockModel).where(BlockModel.resolver == MAILBOX_RESOLVER)
      ).all()
      if CanonicalMailbox.model_validate_json(block.content).name == name
    ]
  assert len(matches) <= 1
  return matches[0] if matches else None


def _outgoing(block_id: int) -> collections.abc.Iterator[tuple[RelationModel, dict]]:
  for relation in read_relations(block_id, include_in=False):
    try:
      value = json.loads(relation.content)
    except json.JSONDecodeError:
      continue
    if isinstance(value, dict):
      yield relation, value


def _locator(mailbox_id: int, uid: int) -> RelationModel | None:
  matches = [
    link
    for link, value in _outgoing(mailbox_id)
    if value.get("type") == "contains" and value.get("uid") == uid
  ]
  assert len(matches) <= 1
  return matches[0] if matches else None


def _components(email_id: int) -> list[tuple[BlockModel, str]]:
  result = []
  for link, value in _outgoing(email_id):
    if value.get("role") in {"body", "attachment", "inline"}:
      block = read_block(link.to_block_id)
      assert block is not None
      result.append((block, value["role"]))
  return result


def _flag_names(mailbox_id: int, uid: int) -> set[str]:
  locator = _locator(mailbox_id, uid)
  assert locator is not None
  return {flag.name for flag in ContainsRelation.model_validate_json(locator.content).flags}


def _graph_counts() -> tuple[int, int]:
  with TestSession() as db:
    return (
      len(db.exec(sqlmodel.select(BlockModel)).all()),
      len(db.exec(sqlmodel.select(RelationModel)).all()),
    )


def _source(source_id: int) -> SourceModel:
  with TestSession() as db:
    return db.get_one(SourceModel, source_id)


def _set_source_config(source_id: int, config: MailSourceConfig) -> None:
  with TestSession.begin() as db:
    db.get_one(SourceModel, source_id).config = config.model_dump(mode="json")


def _imap_parameters(dovecot: DovecotHarness) -> dict[str, str | int]:
  return {
    "host": "127.0.0.1",
    "port": dovecot.port,
    "security": "plain",
    "username": dovecot.username,
    "password": dovecot.password,
  }


@pytest.fixture
async def source(dovecot: DovecotHarness, mail_source_type: str) -> SourceModel:
  return await SourceManager.create(
    mail_source_type,
    nickname="Real Dovecot acceptance",
    config={
      "protocol": "imap",
      "parameters": _imap_parameters(dovecot),
      "excluded_mailboxes": None,
      "ordinary_mark_as_seen": True,
      "backfill_mark_as_seen": False,
      "synchronize_deletions": False,
    },
  )


async def test_same_uid_in_recreated_mailbox_cannot_supply_bytes_or_receive_flags(
  dovecot: DovecotHarness, source: SourceModel
):
  assert source.id is not None
  name = "Rotating"
  when = source.created_at + datetime.timedelta(seconds=5)
  message = CORPUS / "current-reply.eml"
  dovecot.create_mailbox(name)
  uid = dovecot.append(name, message, internal_date=when)
  await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  reply = _email("deep-module-reply@inkcre.acceptance")
  mailbox = _mailbox(name)
  assert reply and reply.id and mailbox and mailbox.id
  part = next(block for block, role in _components(reply.id) if role == "attachment")
  edge = _locator(mailbox.id, uid)
  assert edge is not None
  fact = MailboxFact(
    mailbox=CanonicalMailbox.model_validate_json(mailbox.content),
    uid_validity=ContainsRelation.model_validate_json(edge.content).uid_validity,
  )

  with dovecot.connect() as client:
    assert client.rename(name, "Original")[0] == "OK"
  dovecot.create_mailbox(name)
  assert dovecot.append(name, message, internal_date=when) == uid
  resolver = ResolverManager.get(part)
  assert isinstance(resolver, MailMimePartResolver)
  with pytest.raises(MailMaterializationUnavailable, match="UIDVALIDITY"):
    await resolver.materialize_content()
  assert part.id and not read_relations(part.id, include_in=False, content="content")
  async with IMAPAdapter(
    MailSourceConfig.model_validate(source.config).parameters
  ) as adapter:
    with pytest.raises(MailAdapterError, match="UIDVALIDITY"):
      await adapter.mark_seen(fact, uid)
  assert "\\Seen" not in dovecot.flags(name, uid)


async def test_mail_collection_backfill_and_materialization(
  dovecot: DovecotHarness, source: SourceModel, exclude_mailbox
) -> None:
  dovecot.create_mailbox("Excluded")
  historical_uid = dovecot.append(
    "INBOX",
    CORPUS / "historical-parent.eml",
    internal_date=datetime.datetime(2026, 8, 1, 9, tzinfo=UTC),
  )
  assert source.id is not None
  current_date = source.created_at + datetime.timedelta(seconds=5)
  reply_uid = dovecot.append(
    "INBOX",
    CORPUS / "current-reply.eml",
    internal_date=current_date,
    flags=("\\Flagged",),
  )
  removal_uid = dovecot.append(
    "INBOX",
    CORPUS / "removal-candidate.eml",
    internal_date=current_date + datetime.timedelta(seconds=1),
  )
  dovecot.append(
    "Excluded",
    CORPUS / "current-reply.eml",
    internal_date=current_date,
  )

  first = await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  assert first.state["diagnostics"] == []
  assert first.state["counts"]["messages"] == 2
  inbox = _mailbox("INBOX")
  assert inbox is not None and inbox.id is not None
  assert _mailbox("Excluded") is None
  assert _email("safety-property-historical@inkcre.acceptance") is None

  reply = _email("deep-module-reply@inkcre.acceptance")
  removal = _email("ownership-before-mechanism@inkcre.acceptance")
  sparse_parent = _email("deep-module-parent@inkcre.acceptance")
  assert reply is not None and reply.id is not None
  assert removal is not None and removal.id is not None
  assert sparse_parent is not None and sparse_parent.id is not None
  assert CanonicalEmail.model_validate_json(sparse_parent.content).subject is None
  assert _locator(inbox.id, reply_uid).to_block_id == reply.id  # type: ignore[union-attr]
  assert _locator(inbox.id, removal_uid).to_block_id == removal.id  # type: ignore[union-attr]
  assert "\\Seen" in dovecot.flags("INBOX", reply_uid)
  assert {"\\Flagged", "\\Seen"} <= _flag_names(inbox.id, reply_uid)

  components = _components(reply.id)
  assert {role for _, role in components} == {
    "body",
    "inline",
    "attachment",
  }
  assert sum(block.resolver == MIME_PART_RESOLVER for block, _ in components) == 2
  participant_roles = {
    value["role"]
    for link, value in _outgoing(reply.id)
    if (target := read_block(link.to_block_id)) is not None
    and target.resolver == EMAIL_ADDRESS_RESOLVER
  }
  assert participant_roles == {"from", "to", "cc"}

  before_repeat = _graph_counts()
  repeated = await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  assert repeated.state["diagnostics"] == []
  assert _graph_counts() == before_repeat

  parent_uid = dovecot.append(
    "INBOX",
    CORPUS / "missing-parent.eml",
    internal_date=current_date + datetime.timedelta(seconds=2),
  )
  dovecot.replace_flags("INBOX", reply_uid, ("\\Answered",))
  await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  completed_parent = _email("deep-module-parent@inkcre.acceptance")
  assert completed_parent is not None and completed_parent.id == sparse_parent.id
  assert CanonicalEmail.model_validate_json(completed_parent.content).subject
  assert _locator(inbox.id, parent_uid).to_block_id == completed_parent.id  # type: ignore[union-attr]
  assert _flag_names(inbox.id, reply_uid) == {"\\Answered"}

  solved = await ResolverManager.get(reply).get_solved_content(materialize_missing=False)
  assert isinstance(solved, SolvedEmail)
  assert len(solved.bodies) == 2
  assert len(solved.mime_parts) == 2
  index = solved.model_dump(mode="json")
  assert all("content" not in entry["block"] for entry in index["bodies"])
  assert all(set(part["solved_content"]) == {"root"} for part in index["mime_parts"])
  assert "deep-module-field-note.pdf" in {
    part["solved_content"]["root"]["filename"] for part in index["mime_parts"]
  }
  with TestSession() as db:
    assert len(db.exec(sqlmodel.select(StorageBlobModel)).all()) == 0

  inline = next(block for block, role in components if role == "inline")
  attachment = next(block for block, role in components if role == "attachment")
  lexical = await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(max_records=500)
  )
  assert lexical.failed == 0
  attachment_match = await LexicalRetrievalManager.retrieve_local(
    "deep-module-field-note.pdf"
  )
  assert attachment_match.matches[0].block.id == attachment.id
  with TestSession() as db:
    assert len(db.exec(sqlmodel.select(StorageBlobModel)).all()) == 0
  assert attachment.id and not read_relations(
    attachment.id, include_in=False, content="content"
  )

  inline_root = CanonicalMimePart.model_validate_json(inline.content)
  assert inline_root.content_id == "architecture-map@inkcre.acceptance"
  resolver = ResolverManager.get(inline)
  assert isinstance(resolver, MailMimePartResolver)
  stored = await resolver.materialize_content()
  assert stored is not None

  materialized = await resolver.get_solved_content(materialize_missing=False)
  assert materialized.content is not None
  assert materialized.content.block.id == stored.id
  assert materialized.content.block.resolver == "core.image.v1"
  assert materialized.content.block.storage == -4
  with TestSession() as db:
    blobs = db.exec(sqlmodel.select(StorageBlobModel)).all()
    assert len(blobs) == 1 and blobs[0].data.startswith(b"\x89PNG")

  configured = MailSourceConfig.model_validate(_source(source.id).config)
  _set_source_config(
    source.id,
    configured.model_copy(
      update={
        "parameters": configured.parameters.model_copy(
          update={"password": "remote-access-disabled"}
        )
      }
    ),
  )
  existing = await ResolverManager.get(inline).get_solved_content()
  assert isinstance(existing, SolvedMimePart) and existing.content is not None
  part = ResolverManager.get(attachment)
  assert isinstance(part, MailMimePartResolver)
  assert (await part.get_solved_content()).content is None
  with pytest.raises(MailMaterializationUnavailable):
    await part.get_solved_content(materialize_missing=True)
  _set_source_config(source.id, configured)
  assert (await part.get_solved_content(materialize_missing=True)).content is not None

  checkpoint_before = MailSourceState.model_validate(_source(source.id).state)
  backfill = await run_source_job(
    SOURCE_BACKFILL_JOB_TYPE,
    source.id,
    {"since": "2026-08-01", "before": "2026-08-02"},
  )
  assert backfill.state["diagnostics"] == []
  historical = _email("safety-property-historical@inkcre.acceptance")
  assert historical is not None
  assert "\\Seen" not in dovecot.flags("INBOX", historical_uid)
  assert MailSourceState.model_validate(_source(source.id).state) == checkpoint_before

  graph_after_backfill = _graph_counts()
  await run_source_job(
    SOURCE_BACKFILL_JOB_TYPE,
    source.id,
    {"since": "2026-08-01", "before": "2026-08-02"},
  )
  assert _graph_counts() == graph_after_backfill
  empty = await run_source_job(
    SOURCE_BACKFILL_JOB_TYPE,
    source.id,
    {"since": "2026-08-02", "before": "2026-08-03"},
  )
  assert empty.state["messages"] == 0

  inherited = MailSourceConfig.model_validate(_source(source.id).config)
  assert inherited.excluded_mailboxes is not None
  assert inherited.excluded_mailboxes.names == ["Excluded"]
  exclude_mailbox("Archive")
  await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  unchanged = MailSourceConfig.model_validate(_source(source.id).config)
  assert unchanged.excluded_mailboxes is not None
  assert unchanged.excluded_mailboxes.names == ["Excluded"]
  _set_source_config(source.id, unchanged.model_copy(update={"excluded_mailboxes": None}))
  await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  rematerialized = MailSourceConfig.model_validate(_source(source.id).config)
  assert rematerialized.excluded_mailboxes is not None
  assert rematerialized.excluded_mailboxes.names == ["Archive"]

  dovecot.expunge("INBOX", removal_uid)
  await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  assert _locator(inbox.id, removal_uid) is not None

  synchronized = rematerialized.model_copy(update={"synchronize_deletions": True})
  _set_source_config(source.id, synchronized)
  dovecot.expunge("INBOX", parent_uid)
  await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  assert _locator(inbox.id, parent_uid) is None
  assert _locator(inbox.id, removal_uid) is not None
  assert _email("deep-module-parent@inkcre.acceptance") is not None
  assert _email("ownership-before-mechanism@inkcre.acceptance") is not None


async def test_reply_draft_preserves_unread_and_survives_retry(
  mail_source_type: str, dovecot: DovecotHarness
) -> None:
  dovecot.create_mailbox("Drafts")
  source = await SourceManager.create(
    mail_source_type,
    config={"parameters": _imap_parameters(dovecot)},
  )
  assert source.id is not None
  uid = dovecot.append(
    "INBOX",
    CORPUS / "current-reply.eml",
    internal_date=source.created_at + datetime.timedelta(seconds=5),
  )
  result = await run_source_job(SOURCE_COLLECT_JOB_TYPE, source.id)
  assert result.state["diagnostics"] == []
  assert "\\Seen" not in dovecot.flags("INBOX", uid)

  original = _email("deep-module-reply@inkcre.acceptance")
  assert original is not None and original.id is not None
  preview = await prepare_draft(
    PrepareDraft(
      source=source.id,
      sender="notes@inkcre.test",
      reply_to=original.id,
      body="Thanks for the example.",
    )
  )
  save = SaveDraft(draft=preview.draft, sha256=preview.sha256, mailbox="Drafts")
  assert not (await save_draft(save)).already_present
  assert (await save_draft(save)).already_present
  assert "\\Seen" not in dovecot.flags("INBOX", uid)

  with dovecot.connect() as client:
    assert client.select("Drafts", readonly=True) == ("OK", [b"1"])
    status, data = client.fetch("1", "(FLAGS BODY.PEEK[HEADER.FIELDS (TO IN-REPLY-TO)])")
    assert status == "OK" and isinstance(data[0], tuple)
    flags, headers = data[0]
    assert b"\\Draft" in flags
    assert b"To: barbara@example.test" in headers
    assert b"In-Reply-To: <deep-module-reply@inkcre.acceptance>" in headers
