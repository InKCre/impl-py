"""Real persistence checks for publication grouping and reading modes."""

import datetime

import pytest

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.persistence.source.uow import source_uow
from extensions.mail.newsletter import MAILING_LIST_RESOLVER, NEWSLETTER_HTML_RESOLVER
from extensions.mail.management import ManageMailingList
from extensions.mail.reconcile import MailGraphReconciler
from extensions.mail.resolver import EmailResolver
from extensions.mail.schema import (
  BodyFact,
  CanonicalEmail,
  CanonicalMailbox,
  CanonicalMailingList,
  MailboxFact,
  MessageFact,
)
from tests.extensions.mail.test_newsletter import HTML


pytestmark = pytest.mark.database


async def test_publication_grouping_replay_keeps_the_historical_body(source):
  publication = CanonicalMailingList(list_id="weekly.example.org", name="Research Weekly")
  message = MessageFact(
    uid=1,
    uid_validity=1,
    root=CanonicalEmail(
      message_id="issue-1@example.org",
      subject="Weekly research",
      authored_at=datetime.datetime(2026, 10, 20, tzinfo=datetime.timezone.utc),
    ),
    mailing_list=publication,
    bodies=(BodyFact(part_id="1", media_type="text/html", content=HTML),),
  )
  async with source_uow() as uow:
    reconciler = await MailGraphReconciler.for_source(uow, source)
    mailbox = await reconciler.ensure_mailbox(
      MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=1)
    )
    first = await reconciler.reconcile_message(mailbox, message)
    again = await reconciler.reconcile_message(mailbox, message)
    assert first.id == again.id
    second = await reconciler.reconcile_message(
      mailbox,
      message.model_copy(
        update={
          "uid": 2,
          "root": message.root.model_copy(update={"message_id": "issue-2@example.org"}),
        }
      ),
    )
    assert second.id != first.id
    duplicate = await reconciler.reconcile_message(
      mailbox, message.model_copy(update={"uid": 3})
    )
    assert duplicate.id != first.id
    legacy_fact = message.model_copy(
      update={
        "uid": 4,
        "mailing_list": None,
        "root": message.root.model_copy(update={"message_id": "legacy@example.org"}),
      }
    )
    legacy = await reconciler.reconcile_message(mailbox, legacy_fact)
    assert legacy.id is not None
    relations = await uow.graph.relations.get(legacy.id, include_in=False)
    old_body_id = next(
      item.to_block_id for item in relations if '"role":"body"' in item.content
    )
    old_body = await uow.graph.blocks.get(old_body_id)
    assert old_body is not None
    assert old_body.resolver == "core.html.v1"
    await reconciler.reconcile_message(
      mailbox, legacy_fact.model_copy(update={"mailing_list": publication})
    )
    stored = await uow.graph.blocks.get(old_body_id)
    assert stored is not None and stored.resolver == "core.html.v1"
    assert stored.content == HTML
    publications = await uow.graph.blocks.find_json_field(
      MAILING_LIST_RESOLVER, "list_id", publication.list_id
    )
    assert len(publications) == 1
    assert publications[0].id is not None
    published = await uow.graph.relations.get(
      publications[0].id, include_in=False, content="publishes"
    )
    assert {item.to_block_id for item in published} == {
      first.id,
      second.id,
      duplicate.id,
      legacy.id,
    }
    assert len(published) == 4
    duplicate_publication = await uow.graph.blocks.create(
      BlockForm(resolver=MAILING_LIST_RESOLVER, content=publication.model_dump_json())
    )
    historical_issue = await uow.graph.blocks.create(
      BlockForm(
        resolver="extensions.mail.email.v1",
        content=message.root.model_copy(
          update={"message_id": "older@example.org"}
        ).model_dump_json(),
      )
    )
    assert duplicate_publication.id is not None and historical_issue.id is not None
    await uow.graph.relations.create(
      duplicate_publication.id, historical_issue.id, "publishes"
    )
    await reconciler.reconcile_message(mailbox, message)
    assert (
      len(
        await uow.graph.blocks.find_json_field(
          MAILING_LIST_RESOLVER, "list_id", publication.list_id
        )
      )
      == 2
    )

  solved = await ResolverManager.get(first).get_solved_content(materialize_missing=False)
  assert solved.mailing_lists[0].solved_content.list_id == publication.list_id
  assert "Preview noise" not in solved.bodies[0].solved_content
  listing = publications[0]
  assert (
    await ResolverManager.get(listing).get_solved_content()
  ).list_id == publication.list_id
  assert "Preview noise" not in await EmailResolver(legacy).get_text()
  issues = await ResolverManager.invoke_method(listing, "read_issues", {})
  assert len(issues) == 5


@pytest.mark.usefixtures("job_execution")
async def test_manage_existing_list_round_trip(monkeypatch, source):
  from app.business.extension import EXTENSION_HOST
  from tests.jobs import execute_job
  from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
  from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
  from extensions.mail.newsletter import NEWSLETTER_TEXT_RESOLVER

  monkeypatch.setitem(EXTENSION_HOST.running, "inkcre/mail", object())

  declared = CanonicalMailingList(list_id="news.example.org", name="Publisher Ltd")
  plain = "Article\nUnsubscribe: https://example.org/remove"

  async def collect(uid):
    async with source_uow() as uow:
      reconciler = await MailGraphReconciler.for_source(uow, source)
      mailbox = await reconciler.ensure_mailbox(
        MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=1)
      )
      return await reconciler.reconcile_message(
        mailbox,
        MessageFact(
          uid=uid,
          uid_validity=1,
          root=CanonicalEmail(message_id=f"notice-{uid}@example.org", subject="Notice"),
          mailing_list=declared,
          bodies=(
            BodyFact(part_id="1", media_type="text/plain", content=plain),
            BodyFact(part_id="2", media_type="text/html", content=HTML),
          ),
        ),
      )

  first = await collect(1)
  async with source_uow() as uow:
    (publication,) = await uow.graph.blocks.find_json_field(
      MAILING_LIST_RESOLVER, "list_id", declared.list_id
    )
    assert publication.id is not None
    second = await uow.graph.blocks.create(
      BlockForm(resolver=MAILING_LIST_RESOLVER, content='{"list_id":"news.example.org"}')
    )
    # An attachment with the same payload must never follow the body mode.
    unrelated = await uow.graph.blocks.create(
      BlockForm(resolver="core.text.v1", content=plain)
    )
    assert first.id is not None and unrelated.id is not None
    await uow.graph.relations.create(first.id, unrelated.id, '{"role":"attachment"}')

  async def manage(name, enabled):
    result = await execute_job(
      ManageMailingList.type,
      {"block": second.id, "display_name": name, "as_newsletter": enabled},
    )
    return result.state

  async def read(message):
    return await ResolverManager.get(message).get_solved_content(
      refresh=True, materialize_missing=False
    )

  async def indexed():
    result = await LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(max_records=500)
    )
    assert result.failed == 0
    hits = await LexicalRetrievalManager.retrieve_local("Studio Dispatch")
    return {hit.block.id for hit in hits.matches}

  original = await read(first)
  stored = {b.block.id: b.block.resolver for b in original.bodies}
  assert set(stored.values()) == {NEWSLETTER_TEXT_RESOLVER, NEWSLETTER_HTML_RESOLVER}
  assert not await indexed()
  assert await manage(" Studio Dispatch ", True) == {"lists": 2, "bodies_changed": 0}
  assert await indexed() == {publication.id, second.id}
  current = (await read(first)).mailing_lists[0]
  renamed = current.solved_content
  assert renamed.name == "Publisher Ltd" and renamed.display_name == "Studio Dispatch"
  label = await ResolverManager.get(current.block).get_label()
  assert "Studio Dispatch" in label

  assert (await manage("Studio Dispatch", False))["bodies_changed"] == 0
  assert (await collect(1)).id == first.id
  new = await collect(2)
  for message in (first, new):
    ordinary = await read(message)
    assert ordinary.mailing_lists[0].solved_content.as_newsletter is False
    assert {b.solved_content for b in ordinary.bodies} == {plain, HTML}
    assert "Preview noise" in await EmailResolver(message).get_text()
    assert not await ResolverManager.invoke_method(message, "read_references", {})

  assert (await manage(None, True))["bodies_changed"] == 0
  assert not await indexed()
  for message in (first, new):
    restored = await read(message)
    assert restored.mailing_lists[0].solved_content == declared
    assert all("Unsubscribe" not in b.solved_content for b in restored.bodies)
    assert "Preview noise" not in await EmailResolver(message).get_text()
    assert await ResolverManager.invoke_method(message, "read_references", {})
    if message is first:
      assert {b.block.id: b.block.resolver for b in restored.bodies} == stored
    else:
      assert {b.block.resolver for b in restored.bodies} == {"core.text.v1", "core.html.v1"}
  async with source_uow() as uow:
    attachment = await uow.graph.blocks.get(unrelated.id)
    assert attachment is not None and attachment.resolver == "core.text.v1"
