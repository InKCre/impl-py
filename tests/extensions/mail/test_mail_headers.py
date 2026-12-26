"""Replay Mail header observations against persisted, possibly ambiguous identities."""

from uuid import uuid4

import pytest

from tests.database import TestSession, delete_blocks, seed_blocks, seed_relation

from inkcre_core.persistence.source.uow import SourceUnitOfWork, source_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm
from extensions.mail.reconcile import EMAIL_RESOLVER, MailGraphReconciler
from extensions.mail.resolver import EmailResolver
from extensions.mail.schema import (
  CanonicalEmail,
  CanonicalMailbox,
  CanonicalMimePart,
  MailboxFact,
  MessageFact,
  MimePartFact,
  ParticipantFact,
  SolvedEmail,
)


pytestmark = pytest.mark.database


async def _mailbox(uow: SourceUnitOfWork) -> tuple[MailGraphReconciler, BlockModel]:
  source = await uow.graph.blocks.create(BlockForm(resolver="core.text.v1", content="Mail"))
  mail = MailGraphReconciler(uow, source)
  inbox = await mail.ensure_mailbox(
    MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=4)
  )
  return mail, inbox


def test_replay_retains_unchanged_edges_and_header_order(async_runner):
  async def journey():
    address = f"{uuid4()}@example.org"
    refs = tuple(f"{uuid4()}@example.org" for _ in range(2))
    first = ParticipantFact(role="to", order=0, address=address)
    message = MessageFact(
      uid=7,
      uid_validity=4,
      root=CanonicalEmail(message_id=f"{uuid4()}@example.org"),
      participants=(
        first,
        first.model_copy(update={"order": 1}),
        first.model_copy(update={"role": "cc"}),
      ),
      in_reply_to=(refs[1],),
      references=refs,
    )
    async with source_uow() as uow:
      mail, inbox = await _mailbox(uow)
      email = await mail.reconcile_message(inbox, message)
      assert email.id and mail.source_block.id
      await uow.graph.relations.create(email.id, mail.source_block.id, "user link")
      edges = await uow.graph.relations.get(email.id, include_in=False)
      original = {r.content: r.id for r in edges}
      source = mail.source_block

    async with source_uow() as uow:
      mail = MailGraphReconciler(uow, source)
      assert (await mail.reconcile_message(inbox, message)).id == email.id
      edges = await uow.graph.relations.get(email.id, include_in=False)
      assert {r.content: r.id for r in edges} == original

      renamed = first.model_copy(update={"display_name": "New"})
      edited = message.model_copy(
        update={
          "participants": (renamed, *message.participants[1:]),
          "references": (refs[1], *refs[1:]),
          "in_reply_to": (),
        }
      )
      await mail.reconcile_message(inbox, edited)
      after = await uow.graph.relations.get(email.id, include_in=False)
      retained = {r.id for r in after}
      assert original["user link"] in retained
      assert original["reference:1"] in retained
      assert original["reference:0"] not in retained

    solved = await EmailResolver(email).get_solved_content(materialize_missing=False)
    assert isinstance(solved, SolvedEmail)
    assert not solved.parents
    participants = [p["relation"] for p in solved.participants]
    assert [(p["role"], p["display_name"]) for p in participants] == [
      ("to", "New"),
      ("to", None),
      ("cc", None),
    ]
    assert (
      tuple(r.solved_content.root.message_id for r in solved.references)
      == edited.references
    )
    assert inbox.id and source.id
    delete_blocks([email.id, inbox.id, source.id, *(r.to_block_id for r in edges)])

  async_runner.run(journey())


def test_reply_graph_refreshes_shared_ancestors_and_rejects_cycles(async_runner):
  def email(name: str) -> BlockForm:
    return BlockForm(
      resolver=EMAIL_RESOLVER, content=CanonicalEmail(message_id=name).model_dump_json()
    )

  with TestSession() as db, db.begin():
    root, parent, reply = seed_blocks(map(email, ("first", "second", "reply")), db)
    assert root.id and parent.id and reply.id
    seed_relation(reply.id, parent.id, "parent:0", db)
    seed_relation(parent.id, root.id, "parent:0", db)
    seed_relation(reply.id, root.id, "reference:0", db)

  reader = EmailResolver(reply)

  def ancestor_id(*, refresh: bool) -> str:
    solved = async_runner.run(reader.get_solved_content(refresh=refresh))
    assert isinstance(solved, SolvedEmail)
    ancestor = solved.parents[0].solved_content.parents[0].solved_content
    assert ancestor.root.message_id == solved.references[0].solved_content.root.message_id
    return ancestor.root.message_id

  try:
    assert ancestor_id(refresh=False) == "first"
    with TestSession() as db, db.begin():
      db.get_one(BlockModel, root.id).content = email("edited").content
    assert ancestor_id(refresh=True) == "edited"
    seed_relation(root.id, reply.id, "parent:0")
    with pytest.raises(RecursionError, match="Circular Mail reference"):
      async_runner.run(reader.get_solved_content(refresh=True))
  finally:
    delete_blocks([root.id, parent.id, reply.id])


def test_ambiguous_references_keep_their_own_anchors_on_replay(async_runner):
  async def journey():
    async with source_uow() as uow:
      mail, inbox = await _mailbox(uow)
      graph = uow.graph
      ref = f"{uuid4()}@example.org"
      candidates = await graph.blocks.create_many(
        BlockForm(
          resolver=EMAIL_RESOLVER, content=CanonicalEmail(message_id=ref).model_dump_json()
        )
        for _ in range(2)
      )
      message = MessageFact(
        uid=9,
        uid_validity=4,
        root=CanonicalEmail(message_id=f"{uuid4()}@example.org"),
        in_reply_to=(ref,),
        references=(ref, ref),
      )
      email = await mail.reconcile_message(inbox, message)
      assert email.id and inbox.id and mail.source_block.id
      edges = await graph.relations.get(email.id, include_in=False)
      anchors = {r.to_block_id for r in edges}
      assert len(anchors) == 3 and anchors.isdisjoint(b.id for b in candidates)
      [membership] = await graph.relations.get(inbox.id, include_in=False)
      await graph.relations.create(inbox.id, email.id, membership.content)
      assert (await mail.reconcile_message(inbox, message)).id == email.id
      assert len(await graph.relations.get(inbox.id, include_in=False)) == 2
      assert not await mail.reconcile_flag_change(inbox, 4, 9, ("\\Seen",))
      assert not await mail.remove_occurrence(inbox, 4, 9)
      replay = await graph.relations.get(email.id, include_in=False)
      assert {r.id for r in replay} == {r.id for r in edges}
      for block_id in anchors | {
        email.id,
        inbox.id,
        mail.source_block.id,
        *(b.id for b in candidates),
      }:
        assert block_id and await graph.blocks.delete(block_id)

  async_runner.run(journey())


def test_uid_filter_keeps_ambiguous_legacy_memberships(async_runner):
  async def journey():
    async with source_uow() as uow:
      mail, inbox = await _mailbox(uow)
      email = await mail.reconcile_message(
        inbox, MessageFact(uid=1, uid_validity=4, root=CanonicalEmail())
      )
      assert inbox.id and email.id and mail.source_block.id
      repo = uow.graph.relations
      await repo.create(inbox.id, email.id, '{"type":"contains","uid_validity":4,"uid":10}')
      await repo.create(inbox.id, email.id, "not JSON")
      for content in (
        '{"uid": 1, "type": "contains", "uid_validity": 4}',
        '{"uid":true,"type":"contains","uid_validity":4}',
        r'{"uid":1,"type":"contains","uid_validity":4,"flags":[{"name":"x\u0000y"}]}',
      ):
        duplicate = await repo.create(inbox.id, email.id, content)
        assert not await mail.remove_occurrence(inbox, 4, 1)
        assert duplicate.id
        await repo.delete_many({duplicate.id})
      assert await mail.remove_occurrence(inbox, 4, 1)
      for block_id in (email.id, inbox.id, mail.source_block.id):
        assert await uow.graph.blocks.delete(block_id)

  async_runner.run(journey())


def test_email_id_stays_within_source_and_never_absorbs_a_second_uid(async_runner):
  async def journey():
    async with source_uow() as uow:
      mail, inbox = await _mailbox(uow)
      other, unrelated = await _mailbox(uow)
      archive = await mail.ensure_mailbox(
        MailboxFact(mailbox=CanonicalMailbox(name="Archive"), uid_validity=4)
      )
      message = MessageFact(
        uid=1, uid_validity=4, root=CanonicalEmail(email_id=str(uuid4()))
      )
      first = await mail.reconcile_message(inbox, message)
      foreign = await other.reconcile_message(unrelated, message)
      assert first.id != foreign.id
      assert (await mail.reconcile_message(archive, message)).id == first.id
      second = await mail.reconcile_message(inbox, message.model_copy(update={"uid": 2}))
      assert second.id not in {first.id, foreign.id}
      for block in (
        first,
        second,
        foreign,
        archive,
        inbox,
        unrelated,
        mail.source_block,
        other.source_block,
      ):
        assert block.id and await uow.graph.blocks.delete(block.id)

  async_runner.run(journey())


def test_mime_reuse_checks_membership_beyond_first_page(async_runner):
  async def journey():
    async with source_uow() as uow:
      mail, inbox = await _mailbox(uow)
      graph = uow.graph
      root = CanonicalEmail(message_id=f"{uuid4()}@example.org")
      used, free = await graph.blocks.create_many(
        BlockForm(resolver=EMAIL_RESOLVER, content=root.model_dump_json()) for _ in range(2)
      )
      assert used.id and inbox.id and mail.source_block.id
      await graph.relations.create(
        inbox.id, used.id, '{"type":"contains","uid_validity":4,"uid":8}'
      )
      await graph.relations.create_many(
        RelationCreateForm(
          from_block_id=mail.source_block.id, to_block_id=used.id, content=f"note {i}"
        )
        for i in range(256)
      )
      part = MimePartFact(
        role="attachment", part_id="2", metadata=CanonicalMimePart(media_type="text/plain")
      )
      message = MessageFact(uid=9, uid_validity=4, root=root, mime_parts=(part,))
      email = await mail.reconcile_message(inbox, message)
      assert email.id and email.id == free.id
      [attachment] = await graph.relations.get(email.id, include_in=False)
      for block_id in (
        attachment.to_block_id,
        email.id,
        used.id,
        inbox.id,
        mail.source_block.id,
      ):
        assert await graph.blocks.delete(block_id)

  async_runner.run(journey())
