"""Real persistence checks for publication grouping and lossless body upgrades."""

import datetime
import os

import pytest

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.source import SourceManager
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.persistence.source.uow import source_uow
from extensions.mail.newsletter import MAILING_LIST_RESOLVER, NEWSLETTER_HTML_RESOLVER
from extensions.mail.reconcile import MailGraphReconciler
from extensions.mail.schema import (
  BodyFact,
  CanonicalEmail,
  CanonicalMailbox,
  CanonicalMailingList,
  MailboxFact,
  MessageFact,
)
from tests.extensions.mail.acceptance.test_mail_vertical import (
  MAIL_SOURCE_TYPE,
  _bootstrap_runtime_catalogs,
  _reset_acceptance_database,
)
from tests.extensions.mail.test_newsletter import HTML


pytestmark = [
  pytest.mark.acceptance,
  pytest.mark.skipif(
    "mail_acceptance" not in os.getenv("INKCRE_TEST_DATABASE_URL", ""),
    reason="requires a disposable mail_acceptance database",
  ),
]


def test_publication_grouping_replay_and_historical_body_upgrade(async_runner):
  _reset_acceptance_database()

  async def journey():
    await _bootstrap_runtime_catalogs()
    source = await SourceManager.create(
      MAIL_SOURCE_TYPE,
      config={
        "parameters": {"host": "mail.invalid", "username": "reader", "password": "test"}
      },
    )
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
      upgraded = await uow.graph.blocks.get(old_body_id)
      assert upgraded is not None
      assert upgraded.resolver == NEWSLETTER_HTML_RESOLVER
      assert upgraded.content == HTML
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
    archive = await ResolverManager.get(publications[0]).get_solved_content(
      materialize_missing=False
    )
    assert len(archive.emails) == 5

  async_runner.run(journey())


@pytest.mark.usefixtures("job_execution")
def test_manage_existing_list_round_trip(async_runner, monkeypatch):
  from app.business.extension import EXTENSION_HOST
  from inkcre_core.business.job import JobManager
  from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
  from inkcre_core.schemas.job import JobStatus
  from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
  from extensions.mail.management import ManageMailingList
  from extensions.mail.newsletter import NEWSLETTER_TEXT_RESOLVER

  _reset_acceptance_database()
  monkeypatch.setitem(EXTENSION_HOST.running, "inkcre/mail", object())

  async def journey():
    await _bootstrap_runtime_catalogs()
    source = await SourceManager.create(
      MAIL_SOURCE_TYPE,
      config={
        "parameters": {"host": "mail.invalid", "username": "reader", "password": "test"}
      },
    )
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
      job = await JobManager.create(
        ManageMailingList.type,
        {"block": second.id, "display_name": name, "as_newsletter": enabled},
      )
      assert job.id is not None
      assert await JobManager.run(job.id)
      result = await JobManager.get(job.id)
      assert result is not None and result.status == JobStatus.FINISHED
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
    body_ids = {b.block.id for b in original.bodies}
    assert not await indexed()
    assert await manage(" Studio Dispatch ", True) == {"lists": 2, "bodies_changed": 0}
    assert await indexed() == {publication.id, second.id}
    current = (await read(first)).mailing_lists[0]
    renamed = current.solved_content
    assert renamed.name == "Publisher Ltd" and renamed.display_name == "Studio Dispatch"
    label = await ResolverManager.get(current.block).get_label()
    assert "Studio Dispatch" in label

    assert (await manage("Studio Dispatch", False))["bodies_changed"] == 2
    assert (await manage("Studio Dispatch", False))["bodies_changed"] == 0
    assert (await collect(1)).id == first.id
    new = await collect(2)
    for message in (first, new):
      ordinary = await read(message)
      assert ordinary.mailing_lists[0].solved_content.as_newsletter is False
      assert {b.block.resolver for b in ordinary.bodies} == {"core.text.v1", "core.html.v1"}
      assert {b.block.content for b in ordinary.bodies} == {plain, HTML}

    assert (await manage(None, True))["bodies_changed"] == 4
    assert not await indexed()
    restored = await read(first)
    assert restored.mailing_lists[0].solved_content == declared
    assert {b.block.id for b in restored.bodies} == body_ids
    assert {b.block.resolver for b in restored.bodies} == {
      NEWSLETTER_TEXT_RESOLVER,
      NEWSLETTER_HTML_RESOLVER,
    }
    async with source_uow() as uow:
      attachment = await uow.graph.blocks.get(unrelated.id)
      assert attachment is not None and attachment.resolver == "core.text.v1"

  async_runner.run(journey())
