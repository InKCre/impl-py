"""Exercise the Mail Source contract, graph, and summary through actual Jobs."""

import inspect
import json
import os

import pytest
from pydantic import ValidationError

from extensions.mail import expansion
from extensions.mail.reconcile import MailGraphReconciler
from extensions.mail.schema import (
  BodyFact,
  CanonicalEmail,
  CanonicalMailbox,
  CanonicalMailingList,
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
from inkcre_core.business.organization import SynthesisBehaviorResolver
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.source import SOURCE_COLLECT_JOB_TYPE, SourceManager
from inkcre_core.business.source.webpage import Webpage, WebpageError
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.ai import AssistantMessage
from inkcre_core.schemas.job import JobStatus
from tests.extensions.mail.acceptance.test_mail_vertical import (
  MAIL_SOURCE_TYPE,
  _bootstrap_runtime_catalogs,
  _reset_acceptance_database,
  _run_job,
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
  assert MailCollectConfig().newsletter is None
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

  monkeypatch.setattr(expansion, "fetch_webpage", fetch)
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
    assert source.id and issue.id
    before = await SourceManager.get(source.id)
    assert before is not None

    async def run(owner=source, **options):
      assert owner.id
      return await _run_job(
        SOURCE_COLLECT_JOB_TYPE, owner.id, {"newsletter": {"issue": issue.id, **options}}
      )

    discovered = await run()
    assert discovered.status == JobStatus.FINISHED
    assert [item["url"] for item in discovered.state["items"]] == [FIRST, SECOND, VIDEO]
    assert (await run(await create_source(), action="collect")).status == JobStatus.FAILED
    invalid = await run(action="collect", urls=[FIRST, "https://elsewhere.example"])
    assert invalid.status == JobStatus.FAILED
    assert not fetches and not prompts

    register_core_agent_tools()
    (tool,) = AgentManager._bind_tools(("linked_materials",))

    async def expand_from_agent(**options):
      call = tool.input_model.model_validate(
        {"source_id": source.id, "block_id": issue.id, **options}
      )
      output = tool.handler(call)
      assert inspect.isawaitable(output)
      return await output

    with pytest.raises(ToolExecutionError):
      await expand_from_agent(url="https://elsewhere.example")
    with pytest.raises(ValidationError):
      await expand_from_agent(url=FIRST, summary_model=3)
    catalog = await expand_from_agent()
    assert isinstance(catalog, list) and len(catalog) == 3
    assert "editor" not in str(catalog) and not fetches
    collected = await expand_from_agent(url=FIRST)
    assert isinstance(collected, list) and len(collected) == 1
    assert fetches == [FIRST] and not prompts
    first = await run(action="collect", summary_model=3)
    assert first.status == JobStatus.FINISHED
    a, b, c = first.state["items"]
    assert a["status"] == "summary_failed" and a["reason"] == "TimeoutError"
    assert "private provider" not in str(first.state)
    assert b["status"] == "fetch_failed" and b["reason"] == "timeout"
    assert c["status"] == "unsupported" and c["reason"] == "video"
    assert len(prompts) == 1 and FIRST + "-final" in prompts[0]
    assert "editor" not in prompts[0]
    assert (await run()).state["items"][0]["status"] == "collected"

    selected = await run(action="collect", urls=[FIRST], summary_model=3)
    (one,) = selected.state["items"]
    assert one["status"] == "summarized" and one["original"] == a["original"]
    assert len(fetches) == 2
    resumed = await run(action="collect", summary_model=3)
    replay = await run(action="collect", summary_model=3)
    assert replay.state == resumed.state == (await run()).state
    assert [item["status"] for item in replay.state["items"]] == [
      "summarized",
      "summarized",
      "unsupported",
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
        "type": "recommends",
        "title": "First",
        "url": FIRST,
        "section": "Studies",
        "note": "The editor's opinion.",
        "final_url": FIRST + "-final",
      }
      (summary,) = await uow.graph.relations.get_outgoing_many(
        [one["original"]], content="material summary"
      )
      assert summary.to_ == one["summary"]
    with pytest.raises(ValueError, match="independent sources"):
      await SynthesisBehaviorResolver.create_synthesis(
        "Same source twice", [one["original"], one["summary"]]
      )
    solved = await ResolverManager.get(issue).get_solved_content(refresh=True)
    assert len(solved.bodies) == 1

  async_runner.run(journey())
