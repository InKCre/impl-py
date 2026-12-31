"""PostgreSQL round trips for Mailbox-scoped snapshots and legacy applications."""

import json

import pytest

from tests.extensions.mail.graph import mail_graph, mailbox
from inkcre_core.business.source import SourceManager
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.info_base.block import BlockForm
from extensions.mail.reconcile import MAIL_FLAG_RESOLVER, MailGraphReconciler
from extensions.mail.resolver import EmailResolver
from extensions.mail.source import MailSourceBindingError, Source
from extensions.mail.schema import (
  FlagChangeFact,
  IMAPCheckpoint,
  MailAccessBinding,
  CanonicalEmail,
  CanonicalMailbox,
  MailboxFact,
  MailboxChanges,
  MessageFact,
  SolvedEmail,
)


pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


async def test_mailbox_snapshots_replace_without_crossing_occurrences():

  async with source_uow() as uow:
    graph = uow.graph
    mail, inbox = await mail_graph(uow)
    anchor = mail.source_block
    archive = await mailbox(mail, "Archive")
    message = MessageFact(
      uid_validity=4,
      uid=7,
      root=CanonicalEmail(message_id="snapshot@example.org", email_id="provider-id"),
      flags=("\\recent", "\\SEEN", "Work", "work"),
    )
    email = await mail.reconcile_message(inbox, message)
    assert (await mail.reconcile_message(inbox, message)).id == email.id
    copy = message.model_copy(update={"flags": ("\\Draft",)})
    assert (await mail.reconcile_message(archive, copy)).id == email.id
    assert inbox.id and archive.id and email.id and anchor.id
    # No standalone Flag, has or tags is required by either occurrence.
    assert len(await graph.relations.get(email.id)) == 2
    assert len(await graph.relations.get(inbox.id, include_in=False)) == 1
    [original] = await graph.relations.get_outgoing_many((inbox.id,), to_ids=(email.id,))
    assert {
      (flag["name"], flag["description"]) for flag in json.loads(original.content)["flags"]
    } == {
      ("Work", None),
      ("\\Seen", "The message has been read."),
    }
    assert not await mail.reconcile_flag_change(inbox, 5, 7, ())
    assert not await mail.reconcile_flag_change(inbox, 4, 8, ())
    assert await mail.reconcile_flag_change(inbox, 4, 7, ("WORK", "\\Deleted"))

  solved = await EmailResolver(email).get_solved_content(materialize_missing=False)
  assert isinstance(solved, SolvedEmail)
  assert {
    entry["mailbox"].solved_content.name: {
      flag["name"] for flag in entry["relation"]["flags"]
    }
    for entry in solved.mailboxes
  } == {"INBOX": {"Work", "\\Deleted"}, "Archive": {"\\Draft"}}
  assert not solved.flags

  async with source_uow() as uow:
    graph = uow.graph
    mail = MailGraphReconciler(uow, anchor)
    assert await mail.reconcile_flag_change(inbox, 4, 7, ())
    [cleared] = await graph.relations.get_outgoing_many((inbox.id,), to_ids=(email.id,))
    assert cleared.id == original.id
    assert json.loads(cleared.content)["flags"] == []
    assert await mail.reconcile_delta(inbox.id, 4, {}, ((7, 7),)) == (0, 1)
    assert await mail.reconcile_delta(inbox.id, 4, {}, ((7, 7),)) == (0, 0)
    [remaining] = await graph.relations.get(email.id)
    assert remaining.from_block_id == archive.id
    assert json.loads(remaining.content)["flags"][0]["name"] == "\\Draft"
    await mail.clear_stale_epoch(archive.id, 5)
    assert not await graph.relations.get(email.id)


@pytest.mark.parametrize("action", ["snapshot", "expunge", "epoch"])
async def test_retiring_a_legacy_tag_preserves_other_owners_and_references(action):

  async with source_uow() as uow:
    graph = uow.graph
    mail, inbox = await mail_graph(uow)
    note = mail.source_block
    archive = await mailbox(mail, "Archive")
    email = await graph.blocks.create(
      BlockForm(resolver="extensions.mail.email.v1", content='{"subject":"Legacy"}')
    )
    assert inbox.id and archive.id and email.id and note.id
    for box_id in (inbox.id, archive.id):
      await graph.relations.create(
        box_id, email.id, '{"type":"contains","uid_validity":4,"uid":7}'
      )
    flags = []
    for name, owners in (
      ("Seen", [inbox.id]),
      ("Other", [archive.id]),
      ("Shared", [inbox.id, archive.id]),
    ):
      flag = await graph.blocks.create(
        BlockForm(resolver=MAIL_FLAG_RESOLVER, content=json.dumps({"name": name}))
      )
      assert flag.id
      flags.append(flag.id)
      for box_id in owners:
        await graph.relations.create(box_id, flag.id, "has")
      await graph.relations.create(flag.id, email.id, "tags")
    await graph.relations.create(note.id, flags[0], "references")
    await graph.relations.create(inbox.id, note.id, "has")
    await graph.relations.create(note.id, email.id, "tags")

  solved = await EmailResolver(email).get_solved_content(materialize_missing=False)
  assert isinstance(solved, SolvedEmail)
  assert {item["flag"].solved_content.name for item in solved.flags} == {
    "Seen",
    "Other",
    "Shared",
  }

  async with source_uow() as uow:
    graph = uow.graph
    mail = MailGraphReconciler(uow, note)
    if action == "snapshot":
      assert await mail.reconcile_flag_change(inbox, 4, 7, ())
      [membership] = await graph.relations.get_outgoing_many(
        (inbox.id,), to_ids=(email.id,)
      )
      assert json.loads(membership.content)["flags"] == []
    elif action == "expunge":
      assert await mail.reconcile_delta(inbox.id, 4, {}, ((7, 7),)) == (0, 1)
    else:
      await mail.clear_stale_epoch(inbox.id, 5)
    tags = await graph.relations.get(email.id, include_out=False, content="tags")
    assert {edge.from_block_id for edge in tags} == {flags[1], flags[2], note.id}
    assert {edge.content for edge in await graph.relations.get(flags[0])} == {
      "has",
      "references",
    }


async def test_source_lock_preserves_progress_and_detects_deletion(source):
  assert source.id
  reader = Source(_id=source.id)
  binding = MailAccessBinding(
    protocol="imap", host="mail.invalid", port=993, security="tls", username="me"
  )
  # A login that began under a different configuration cannot claim a fresh Source.
  other = binding.model_copy(update={"username": "someone-else"})
  with pytest.raises(MailSourceBindingError):
    await reader._bind(other)
  state = await reader._bind(binding)
  fact = MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=4)
  mailbox_id = await reader._ensure_mailbox(fact, state)
  cursor = IMAPCheckpoint(uid_validity=4, last_uid=7)
  await reader._merge_checkpoint(state, mailbox_id, MailboxChanges(next_checkpoint=cursor))
  state = await reader._bind(binding)
  assert state.checkpoints[str(mailbox_id)] == cursor
  with pytest.raises(MailSourceBindingError):
    await reader._bind(other)

  change = FlagChangeFact(uid=7, uid_validity=4, flags=())
  assert not await reader._apply(state, mailbox_id, change)
  assert await SourceManager.delete(source.id)
  with pytest.raises(MailSourceBindingError):
    await reader._apply(state, mailbox_id, change)
