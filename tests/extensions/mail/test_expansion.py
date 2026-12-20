"""Exercise independent Organization Jobs against a real Mail graph."""

import inspect
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from inkcre_core.business.source import materials
from extensions.mail.reconcile import MAILING_LIST_RESOLVER, MailGraphReconciler
from extensions.mail.schema import (
  BodyFact,
  CanonicalEmail,
  CanonicalMailbox,
  CanonicalMailingList,
  IMAPCheckpoint,
  MailAccessBinding,
  MailboxChanges,
  MailCollectConfig,
  MailboxFact,
  MessageFact,
)
from inkcre_core.business.agent import (
  AgentManager,
  ToolExecutionError,
  register_core_agent_tools,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.organization import SynthesisBehaviorResolver
from inkcre_core.business.organization import jobs as organization_jobs  # noqa: F401
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.source import SourceManager
from inkcre_core.business.job import JobManager
from inkcre_core.database_contract.jobs import (
  MATERIAL_SUMMARY,
  REFERENCE_EXPANSION,
  SOURCE_COLLECT,
)
from inkcre_core.business.organization.reference_policy import CONFIG_KEY, CONFIG_SCHEMA
from inkcre_core.business.organization.summary import current_summary
from inkcre_core.business.source.webpage import Webpage, WebpageError
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.ai import AssistantMessage
from inkcre_core.schemas.job import JobStatus
from tests.extensions.mail.acceptance.test_mail_vertical import (
  MAIL_SOURCE_TYPE,
  _bootstrap_runtime_catalogs,
  _reset_acceptance_database,
)

FIRST = "https://author.example/first"
SECOND = "https://author.example/second"
VIDEO = "https://www.youtube.com/watch?v=012345"
ISSUE = f"""
## Studies
### [First]({FIRST})

The editor's opinion.

### [Second]({SECOND})

### [Video]({VIDEO})
"""


def test_ordinary_collection_never_expands_or_implicitly_pays_for_summaries():
  assert not MailCollectConfig.model_fields
  with pytest.raises(ValidationError):
    MailCollectConfig.model_validate({"newsletter": {"issue": 1, "summary_model": 3}})
  with pytest.raises(ValidationError):
    MailCollectConfig.model_validate({"newsletter": {"issue": 1, "urls": []}})


@pytest.mark.acceptance
@pytest.mark.usefixtures("job_execution")
@pytest.mark.skipif(
  "mail_acceptance" not in os.getenv("INKCRE_TEST_DATABASE_URL", ""),
  reason="requires a disposable mail_acceptance database",
)
def test_expand_one_issue_and_resume_missing_work(async_runner, monkeypatch):
  _reset_acceptance_database()
  fetches = []
  prompts = []

  async def fetch(url):
    fetches.append(url)
    if url == SECOND and fetches.count(SECOND) == 1:
      raise WebpageError("timeout")
    return Webpage(url + "-final", "Primary source", f"Original contribution from {url}.")

  async def chat(model, messages, tools):
    assert not tools and model == 3
    prompts.append(messages[-1].content[0].text)
    if len(prompts) == 1:
      raise TimeoutError("private provider details")
    return AssistantMessage(content='{"summary":"The author describes the study."}')

  monkeypatch.setattr(materials, "fetch_webpage", fetch)
  eligible = AsyncMock(return_value=True)
  monkeypatch.setattr(AIManager, "can_execute", eligible)
  monkeypatch.setattr(AIManager, "chat", chat)

  async def create_source():
    return await SourceManager.create(
      MAIL_SOURCE_TYPE,
      config={"parameters": {"host": "mail.invalid", "username": "me", "password": "test"}},
    )

  async def journey():
    await _bootstrap_runtime_catalogs()
    source = await create_source()
    async with source_uow() as uow:
      reconciler = await MailGraphReconciler.for_source(uow, source)
      box = await reconciler.ensure_mailbox(
        MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=1)
      )
      issue = await reconciler.reconcile_message(
        box,
        MessageFact(
          uid=1,
          uid_validity=1,
          root=CanonicalEmail(message_id="edition@example.org", subject="Studies"),
          mailing_list=CanonicalMailingList(list_id="study.example.org", name="Studies"),
          bodies=(BodyFact(part_id="1", media_type="text/plain", content=ISSUE),),
        ),
      )
      another = await reconciler.reconcile_message(
        box,
        MessageFact(
          uid=2,
          uid_validity=1,
          root=CanonicalEmail(message_id="next@example.org", subject="Follow-up"),
          mailing_list=CanonicalMailingList(list_id="study.example.org", name="Studies"),
          bodies=(
            BodyFact(
              part_id="1",
              media_type="text/plain",
              content=ISSUE.replace("First]", "Again]"),
            ),
          ),
        ),
      )
    assert source.id and issue.id
    before = await SourceManager.get(source.id)
    assert before is not None

    async def run(**options):
      return await _job(REFERENCE_EXPANSION.id, block=issue.id, **options)

    async def summarize():
      return await _job(MATERIAL_SUMMARY.id, references_of=issue.id, model=3)

    discovered = await run()
    assert discovered.status == JobStatus.FINISHED
    assert [item["url"] for item in discovered.state["items"]] == [FIRST, SECOND, VIDEO]
    invalid = await run(action="collect", urls=[FIRST, "https://elsewhere.example"])
    assert invalid.status == JobStatus.FAILED
    eligible.return_value = False
    pending = await JobManager.create(
      MATERIAL_SUMMARY.id, {"references_of": issue.id, "model": 3}
    )
    assert pending.id and not await JobManager.run(pending.id)
    eligible.return_value = True
    assert await JobManager.run(pending.id)
    finished = await JobManager.get(pending.id)
    assert finished and finished.state == {"items": []}
    assert not fetches and not prompts
    mismatch = await run(action="collect", urls=[FIRST], source=source.id)
    assert mismatch.state["items"][0]["reason"] == "source_mismatch"
    assert not fetches

    register_core_agent_tools()
    (tool,) = AgentManager._bind_tools(("linked_materials",))

    async def expand_from_agent(**options):
      call = tool.input_model.model_validate({"block_id": issue.id, **options})
      output = tool.handler(call)
      assert inspect.isawaitable(output)
      return await output

    with pytest.raises(ToolExecutionError):
      await expand_from_agent(url="https://elsewhere.example")
    with pytest.raises(ValidationError):
      await expand_from_agent(url=FIRST, summary_model=3)
    with pytest.raises(ValidationError):
      await expand_from_agent(url=FIRST, source=1)
    catalog = await expand_from_agent()
    assert isinstance(catalog, list) and len(catalog) == 3
    assert "editor" not in str(catalog) and not fetches
    collected = await expand_from_agent(url=FIRST)
    assert isinstance(collected, list) and len(collected) == 1
    assert fetches == [FIRST] and not prompts
    again = await _job(
      REFERENCE_EXPANSION.id, block=another.id, action="collect", urls=[FIRST]
    )
    (duplicate,) = again.state["items"]
    assert (
      duplicate["title"] == "Again" and duplicate["original"] == collected[0]["original"]
    )
    assert fetches == [FIRST]
    first = await run(action="collect")
    assert first.status == JobStatus.FINISHED
    a, b, c = first.state["items"]
    assert a["status"] == "collected" and a["original"] == collected[0]["original"]
    assert b["status"] == "fetch_failed" and b["reason"] == "timeout"
    assert c["status"] == "unsupported" and c["reason"] == "video"
    assert not prompts
    failed = await summarize()
    assert failed.state["items"][0]["reason"] == "TimeoutError"
    assert "private provider" not in str(failed.state)
    assert len(prompts) == 1 and FIRST + "-final" in prompts[0]
    assert "editor" not in prompts[0]
    assert (await run()).state["items"][0]["status"] == "collected"

    (one,) = (await summarize()).state["items"]
    assert one["status"] == "summarized" and one["original"] == a["original"]
    assert len(fetches) == 2
    await run(action="collect")
    await run(action="collect")
    resumed = await summarize()
    replay = await summarize()
    assert replay.state == resumed.state
    assert [item["status"] for item in replay.state["items"]] == [
      "summarized",
      "summarized",
    ]
    assert sorted(fetches) == [FIRST, SECOND, SECOND]
    assert len(prompts) == 3
    after = await SourceManager.get(source.id)
    assert after and after.state == before.state
    async with source_uow() as uow:
      (rec,) = await uow.graph.relations.get_outgoing_many(
        [issue.id], to_ids=[one["original"]]
      )
      assert json.loads(rec.content) == {
        "type": "material reference",
        "role": "recommendation",
        "kind": "web",
        "title": "First",
        "url": FIRST,
        "context": {"section": "Studies", "note": "The editor's opinion."},
        "final_url": FIRST + "-final",
      }
    assert await current_summary(one["original"]) == one["summary"]
    with pytest.raises(ValueError, match="independent sources"):
      await SynthesisBehaviorResolver.create_synthesis(
        "Same source twice", [one["original"], one["summary"]]
      )
    solved = await ResolverManager.get(issue).get_solved_content(refresh=True)
    assert len(solved.bodies) == 1

    # Neither the originating Source nor its network credentials are needed.
    def no_account(*args, **kwargs):
      pytest.fail("attempted to open a Source")

    monkeypatch.setattr(SourceManager, "get_source_ins", no_account)
    async with source_uow() as uow:
      await uow.graph.blocks.edit_block(one["original"], content="Corrected fact")
    assert await current_summary(one["original"]) is None
    updated = await _job(MATERIAL_SUMMARY.id, block=one["original"], model=3)
    assert updated.state["items"][0]["summary"] != one["summary"]
    assert prompts[-1] == "Corrected fact"
    assert len(prompts) == 4
    assert (await run()).status == JobStatus.FINISHED
    assert len(fetches) == 3

  async_runner.run(journey())


async def _job(kind, **options):
  job = await JobManager.create(kind, options)
  assert job.id is not None and await JobManager.run(job.id)
  stored = await JobManager.get(job.id)
  assert stored is not None
  return stored


@pytest.mark.acceptance
@pytest.mark.usefixtures("job_execution")
@pytest.mark.skipif(
  "mail_acceptance" not in os.getenv("INKCRE_TEST_DATABASE_URL", ""),
  reason="requires a disposable mail_acceptance database",
)
def test_archive_automatically_processes_only_the_configured_publication(
  async_runner, monkeypatch
):
  _reset_acceptance_database()
  publication = "studies.example.org"
  box = MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=1)
  markdown = (
    ISSUE
    + """
### [Registration](https://calendly.com/example/demo)
### [Third](https://author.example/third)

The release includes (#42 [https://github.com/org/tool/pull/42] by
https://github.com/contributor).

## Sponsored
### [Offer](https://sponsor.example/offer)
"""
  )
  adapter = MagicMock()
  adapter.binding = MailAccessBinding(
    protocol="imap", host="mail.invalid", port=993, security="tls", username="me"
  )
  adapter.discover_mailboxes = AsyncMock(return_value=[box])
  adapter.read_ordinary_changes = AsyncMock()
  adapter.mark_seen = AsyncMock()
  monkeypatch.setattr(
    "extensions.mail.source.create_mail_adapter", lambda *a, **kw: adapter
  )

  fetches = []
  prompts = []

  async def fetch(url):
    fetches.append(url)
    if url == SECOND:
      raise WebpageError("timeout")
    return Webpage(url, "Original", "Material that can be summarized.")

  async def chat(model, messages, tools):
    assert not tools and model == 3
    prompts.append(messages[-1].content[0].text)
    return AssistantMessage(content='{"summary":"The original describes material."}')

  monkeypatch.setattr(materials, "fetch_webpage", fetch)
  monkeypatch.setattr(AIManager, "can_execute", AsyncMock(return_value=True))
  monkeypatch.setattr(AIManager, "chat", chat)

  def message(uid, list_id):
    return MessageFact(
      uid=uid,
      uid_validity=1,
      root=CanonicalEmail(message_id=f"{uid}@example.org"),
      mailing_list=CanonicalMailingList(list_id=list_id),
      bodies=(BodyFact(part_id="1", media_type="text/plain", content=markdown),),
    )

  async def journey():
    await _bootstrap_runtime_catalogs()
    await DeploymentConfigService.delete(CONFIG_KEY)
    source = await SourceManager.create(
      MAIL_SOURCE_TYPE,
      config={"parameters": {"host": "mail.invalid", "username": "me", "password": "test"}},
    )

    async def archive(*messages):
      adapter.read_ordinary_changes.return_value = MailboxChanges(
        messages=messages,
        next_checkpoint=IMAPCheckpoint(uid_validity=1, last_uid=messages[-1].uid),
      )
      result = await _job(SOURCE_COLLECT.id, source=source.id)
      assert result.status == JobStatus.FINISHED
      assert not result.state["diagnostics"]

    async def expansion_jobs():
      return (await JobManager.list_jobs(type_=REFERENCE_EXPANSION.id))[0]

    await archive(message(1, publication))
    assert not await expansion_jobs()
    async with source_uow() as uow:
      (collection,) = await uow.graph.blocks.find_json_field(
        MAILING_LIST_RESOLVER, "list_id", publication
      )
    assert collection.id is not None
    await DeploymentConfigService.replace(
      CONFIG_KEY,
      CONFIG_SCHEMA,
      {"collections": {str(collection.id): {"max_references": 2, "summary_model": 3}}},
    )

    try:
      await archive(message(2, publication), message(3, "other.example.org"))
      await archive(message(2, publication), message(3, "other.example.org"))
      (queued,) = await expansion_jobs()
      assert queued.parameters["automatic_collection"] == collection.id
      assert not fetches and not prompts
      assert queued.id is not None and await JobManager.run(queued.id)
      expansion = await JobManager.get(queued.id)
      assert expansion is not None and expansion.status == JobStatus.FINISHED
      collected, failed = expansion.state["items"]
      assert collected["url"] == FIRST and collected["status"] == "collected"
      assert failed["url"] == SECOND and failed["reason"] == "timeout"
      assert sorted(fetches) == [FIRST, SECOND]

      summary_id = expansion.state["summary_job"]
      assert await JobManager.run(summary_id)
      summary = await JobManager.get(summary_id)
      assert summary is not None
      (item,) = summary.state["items"]
      assert item["original"] == collected["original"] and item["status"] == "summarized"
      assert len(prompts) == 1

      # A publisher can turn off processing after a new archive, before it is fetched.
      await archive(message(4, publication))
      pending, _ = await expansion_jobs()
      await DeploymentConfigService.delete(CONFIG_KEY)
      assert pending.id is not None and await JobManager.run(pending.id)
      skipped = await JobManager.get(pending.id)
      assert skipped is not None and skipped.state == {"items": []}
      assert sorted(fetches) == [FIRST, SECOND]

      await DeploymentConfigService.replace(
        CONFIG_KEY, CONFIG_SCHEMA, {"collections": {str(collection.id): {}}}
      )
      create_in_uow = JobManager.create_in_uow

      async def fail_admission(job_type, *args, **kwargs):
        job = await create_in_uow(job_type, *args, **kwargs)
        if job_type == REFERENCE_EXPANSION.id:
          raise RuntimeError("Job admission failed after flush")
        return job

      with monkeypatch.context() as isolated:
        isolated.setattr(JobManager, "create_in_uow", fail_admission)
        await archive(message(5, publication))

      assert len(await expansion_jobs()) == 2
      async with source_uow() as uow:
        archived = await uow.graph.relations.get_outgoing_many(
          [collection.id], content="publishes"
        )
      assert len(archived) == 4
    finally:
      await DeploymentConfigService.delete(CONFIG_KEY)

  async_runner.run(journey())
