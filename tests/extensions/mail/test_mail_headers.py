"""Replay Mail header observations against persisted, possibly ambiguous identities."""

import pytest

from tests.extensions.mail.graph import mail_graph, mailbox
from tests.database import TestSession, seed_blocks, seed_relation

from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm
from extensions.mail.reconcile import EMAIL_RESOLVER, MailGraphReconciler
from extensions.mail.resolver import EmailResolver
from extensions.mail.schema import (
  BodyFact,
  CanonicalEmail,
  CanonicalMimePart,
  ComponentRelation,
  MessageFact,
  MimePartFact,
  ParticipantFact,
  SolvedEmail,
)


pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


async def test_replay_retains_unchanged_edges_and_header_order():
  address = "viewer@example.org"
  refs = ("first@example.org", "second@example.org")
  first = ParticipantFact(role="to", order=0, address=address)
  message = MessageFact(
    uid=7,
    uid_validity=4,
    root=CanonicalEmail(message_id="message@example.org"),
    participants=(
      first,
      first.model_copy(update={"order": 1}),
      first.model_copy(update={"role": "cc"}),
    ),
    in_reply_to=(refs[1],),
    references=refs,
  )
  async with source_uow() as uow:
    mail, inbox = await mail_graph(uow)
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
        "bodies": (BodyFact(part_id="1", media_type="text/plain", content="Backfilled"),),
        "references": (refs[1], *refs[1:]),
        "in_reply_to": (),
      }
    )
    await mail.reconcile_message(inbox, edited)
    after = await uow.graph.relations.get(email.id, include_in=False)
    assert original.items() <= {r.content: r.id for r in after}.items()
    replay = edited.model_copy(
      update={"bodies": (edited.bodies[0].model_copy(update={"content": "Changed"}),)}
    )
    await mail.reconcile_message(inbox, replay)
    # Same Message-ID, no provider ID. A delivery to another folder is independent.
    copy = await mail.reconcile_message(await mailbox(mail, "Sent"), replay)
    assert copy.id != email.id

  solved = await EmailResolver(email).get_solved_content(materialize_missing=False)
  assert isinstance(solved, SolvedEmail)
  assert [b.solved_content for b in solved.bodies] == ["Backfilled"]
  assert solved.parents[0].solved_content.message_id == refs[1]
  participants = [p["relation"] for p in solved.participants]
  assert [(p["role"], p["display_name"]) for p in participants] == [
    ("to", None),
    ("to", None),
    ("cc", None),
  ]
  assert tuple(r.solved_content.message_id for r in solved.references) == message.references


async def test_reply_links_follow_header_order_without_expanding_a_thread():
  def email(name: str) -> BlockForm:
    return BlockForm(
      resolver=EMAIL_RESOLVER, content=CanonicalEmail(message_id=name).model_dump_json()
    )

  with TestSession.begin() as db:
    root, parent, reply = seed_blocks(map(email, ("first", "second", "reply")), db)
    assert root.id and parent.id and reply.id
    seed_relation(reply.id, parent.id, "parent:0", db)
    seed_relation(parent.id, root.id, "parent:0", db)
    seed_relation(reply.id, root.id, "reference:0", db)

  reader = EmailResolver(reply)

  async def ancestor_id(*, refresh: bool) -> str:
    solved = await reader.get_solved_content(refresh=refresh)
    assert isinstance(solved, SolvedEmail)
    assert solved.parents[0].block.id == parent.id
    return solved.references[0].solved_content.message_id

  assert await ancestor_id(refresh=False) == "first"
  with TestSession.begin() as db:
    db.get_one(BlockModel, root.id).content = email("edited").content
    seed_relation(root.id, reply.id, "parent:0", db)
  assert await ancestor_id(refresh=True) == "edited"


async def test_ambiguous_references_keep_their_own_anchors_on_replay():
  async with source_uow() as uow:
    mail, inbox = await mail_graph(uow)
    graph = uow.graph
    ref = "ambiguous@example.org"
    candidates = await graph.blocks.create_many(
      BlockForm(
        resolver=EMAIL_RESOLVER, content=CanonicalEmail(message_id=ref).model_dump_json()
      )
      for _ in range(2)
    )
    message = MessageFact(
      uid=9,
      uid_validity=4,
      root=CanonicalEmail(message_id="message@example.org"),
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
    assert await mail.reconcile_delta(inbox.id, 4, {9: ("\\Seen",)}, ((9, 9),)) == (0, 0)
    replay = await graph.relations.get(email.id, include_in=False)
    assert {r.id for r in replay} == {r.id for r in edges}


async def test_uid_filter_keeps_ambiguous_legacy_memberships():
  async with source_uow() as uow:
    mail, inbox = await mail_graph(uow)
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
      assert await mail.reconcile_delta(inbox.id, 4, {}, ((1, 2),)) == (0, 0)
      assert duplicate.id
      await repo.delete_many({duplicate.id})
    assert await mail.reconcile_delta(inbox.id, 4, {}, ((1, 9), (11, 2**32 - 1))) == (0, 1)


async def test_email_id_stays_within_source_and_never_absorbs_a_second_uid():
  async with source_uow() as uow:
    mail, inbox = await mail_graph(uow)
    other, unrelated = await mail_graph(uow)
    archive = await mailbox(mail, "Archive")
    sent = await mailbox(mail, "Sent")

    def observed(uid: int, message_id: str | None = None) -> MessageFact:
      root = CanonicalEmail(email_id="same-provider-id", message_id=message_id)
      return MessageFact(uid=uid, uid_validity=4, root=root)

    message = observed(1)
    first = await mail.reconcile_message(inbox, message)
    assert unrelated.id and first.id
    await uow.graph.relations.create(unrelated.id, first.id, "user link")
    foreign = await other.reconcile_message(unrelated, message)
    assert first.id != foreign.id
    assert (await mail.reconcile_message(archive, message)).id == first.id

    second = await mail.reconcile_message(inbox, observed(2, "second@example.org"))
    assert second.id not in {first.id, foreign.id}
    with pytest.raises(ValueError, match="identity changed"):
      await mail.reconcile_message(inbox, observed(2, "other@example.org"))

    # Both INBOX messages have this EMAILID. A weaker header cannot break the tie.
    third = await mail.reconcile_message(sent, observed(3, "third@example.org"))
    assert third.id not in {first.id, second.id, foreign.id}
    assert CanonicalEmail.model_validate_json(first.content).message_id is None


async def test_mime_reuse_checks_membership_beyond_first_page():
  async with source_uow() as uow:
    mail, inbox = await mail_graph(uow)
    graph = uow.graph
    root = CanonicalEmail(message_id="message@example.org")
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
    (attachment,) = await graph.relations.get(email.id, include_in=False)
    assert ComponentRelation.model_validate_json(attachment.content) == ComponentRelation(
      role="attachment", part_id="2"
    )
    # A later header-only observation cannot become a download source for this part.
    other, archive = await mail_graph(uow)
    plain = MessageFact(uid=1, uid_validity=4, root=root)
    assert (await other.reconcile_message(archive, plain)).id not in {used.id, free.id}
