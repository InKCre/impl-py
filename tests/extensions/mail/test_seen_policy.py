"""Persisted Source choices determine IMAP seen mutations for each collection mode."""

import datetime
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest

from extensions.mail import Extension
from extensions.mail.schema import (
  CanonicalEmail,
  CanonicalMailbox,
  ContainsRelation,
  IMAPCheckpoint,
  MailAccessBinding,
  MailBackfillConfig,
  MailboxChanges,
  MailboxFact,
  MailCollectConfig,
  MailSourceConfig,
  MailSourceState,
  MessageFact,
)
from extensions.mail.source import Source
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.source import (
  SOURCE_BACKFILL_JOB_TYPE,
  SOURCE_COLLECT_JOB_TYPE,
  SourceManager,
)
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceModel, SourceUpdateForm


SOURCE_TYPE = f"{Source.__module__}.{Source.__qualname__}"
PARAMETERS = {"host": "mail.invalid", "username": "test", "password": "test"}


@pytest.mark.database
@pytest.mark.parametrize(
  ("origin", "policy", "ordinary_seen", "backfill_seen"),
  [
    pytest.param("new", {}, False, False, id="new-default"),
    pytest.param(
      "new", {"ordinary_mark_as_seen": True}, True, False, id="new-explicit-seen"
    ),
    pytest.param("catalog", {}, False, False, id="new-on-catalog-peer"),
    pytest.param("stored", {}, False, False, id="stored-without-defaults"),
    pytest.param(
      "stored",
      {"excluded_mailboxes": {"names": [], "special_uses": []}},
      False,
      False,
      id="stored-without-seen-policy",
    ),
    pytest.param(
      "stored", {"ordinary_mark_as_seen": True}, True, False, id="stored-explicit-seen"
    ),
    pytest.param(
      "stored",
      {"ordinary_mark_as_seen": False, "backfill_mark_as_seen": True},
      False,
      True,
      id="stored-explicit-backfill-seen",
    ),
    pytest.param(
      "updated", {"ordinary_mark_as_seen": True}, True, False, id="explicit-update"
    ),
  ],
)
def test_mail_seen_policy(  # noqa: PLR0913 - fixtures and independent policy parameters
  async_runner, monkeypatch, origin, policy, ordinary_seen, backfill_seen
):
  mailbox = MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=1)
  ordinary, historical = (
    MessageFact(
      uid=uid, uid_validity=1, root=CanonicalEmail(message_id=f"{uuid4()}@example.org")
    )
    for uid in (2, 1)
  )
  already_seen = MessageFact(
    uid=3,
    uid_validity=1,
    root=CanonicalEmail(message_id=f"{uuid4()}@example.org"),
    flags=("\\Seen",),
  )
  adapter = MagicMock()
  adapter.binding = MailAccessBinding(
    protocol="imap", host="mail.invalid", port=993, security="tls", username="test"
  )
  adapter.discover_mailboxes = AsyncMock(return_value=[mailbox])
  adapter.read_ordinary_changes = AsyncMock(
    return_value=MailboxChanges(
      messages=(ordinary, already_seen),
      next_checkpoint=IMAPCheckpoint(uid_validity=1, last_uid=3),
    )
  )
  adapter.read_backfill = AsyncMock(return_value=[historical])
  adapter.mark_seen = AsyncMock()
  monkeypatch.setattr(
    "extensions.mail.source.create_mail_adapter", lambda *a, **kw: adapter
  )

  async def journey():
    register_core_resolvers()
    Extension.load_decoders()
    await SourceManager.sync_source_types_async({SOURCE_TYPE: Source})
    catalog = await SourceManager.get_type(SOURCE_TYPE)
    assert catalog is not None
    assert catalog.config_schema["properties"]["ordinary_mark_as_seen"]["default"] is False

    setup = {"parameters": PARAMETERS, **policy}
    if origin == "stored":
      # A legacy row (or one created by a catalog-only Peer) can omit defaults.
      source = SourceModel(type=SOURCE_TYPE, config=setup)
      async with source_uow() as uow:
        await uow.sources.save(source)
    elif origin == "catalog":
      with monkeypatch.context() as catalog_only:
        catalog_only.delitem(SourceManager._SOURCE_CLASSES, SOURCE_TYPE)
        source = await SourceManager.create(SOURCE_TYPE, config=setup)
      assert "ordinary_mark_as_seen" not in source.config
    elif origin == "updated":
      source = await SourceManager.create(SOURCE_TYPE, config={"parameters": PARAMETERS})
      assert source.config["ordinary_mark_as_seen"] is False
      assert source.config["backfill_mark_as_seen"] is False
      assert source.id is not None
      source = await SourceManager.update(source.id, SourceUpdateForm(config=setup))
      assert source.config["ordinary_mark_as_seen"] is True
    else:
      source = await SourceManager.create(SOURCE_TYPE, config=setup)
      assert source.config["ordinary_mark_as_seen"] is ordinary_seen
      assert source.config["backfill_mark_as_seen"] is backfill_seen

    assert source.id is not None
    handler = Source(source.id)
    collect = JobModel(type=SOURCE_COLLECT_JOB_TYPE, timeout_seconds=60)
    await handler.collect(collect, MailCollectConfig())
    assert not collect.state["diagnostics"]
    assert collect.state["counts"]["messages"] == 2
    backfill = JobModel(type=SOURCE_BACKFILL_JOB_TYPE, timeout_seconds=60)
    await handler.backfill(backfill, MailBackfillConfig(since=datetime.date(2026, 1, 1)))
    assert not backfill.state["diagnostics"]
    assert backfill.state["messages"] == 1

    expected = [
      call("INBOX", fact.uid)
      for fact, seen in ((ordinary, ordinary_seen), (historical, backfill_seen))
      if seen
    ]
    assert adapter.mark_seen.await_args_list == expected

    persisted = await SourceManager.get(source.id)
    assert persisted is not None
    config = MailSourceConfig.model_validate(persisted.config)
    assert config.ordinary_mark_as_seen is ordinary_seen
    assert config.backfill_mark_as_seen is backfill_seen
    state = MailSourceState.model_validate(persisted.state)
    (mailbox_id,) = state.checkpoints
    async with source_uow() as uow:
      relations = await uow.graph.relations.get(int(mailbox_id), include_in=False)
    memberships = [
      ContainsRelation.model_validate_json(relation.content) for relation in relations
    ]
    assert {
      membership.uid: {flag.name for flag in membership.flags} for membership in memberships
    } == {
      ordinary.uid: {"\\Seen"} if ordinary_seen else set(),
      historical.uid: {"\\Seen"} if backfill_seen else set(),
      already_seen.uid: {"\\Seen"},
    }

  async_runner.run(journey())
