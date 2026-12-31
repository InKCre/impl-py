"""Query jobs accept only results from complete tool batches."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from app.business.sink import agent_query
from app.business.sink.agent_query import (
  AGENT_QUERY_JOB_TYPE,
  AGENT_QUERY_SINK_TYPE,
  SUBMIT_QUERY_RESULT_TOOL,
  AgentQueryResultMissingError,
  AgentQuerySink,
)
from inkcre_core.business.agent import AgentManager
from inkcre_core.schemas.ai import AssistantMessage, NamedToolChoice, ToolCall
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.sink import SinkModel
from tests.agent.runtime import install_agent, make_thread, script_model


def _submit(key: str, answer: str) -> ToolCall:
  return ToolCall(id=key, tool=SUBMIT_QUERY_RESULT_TOOL, arguments={"answer": answer})


@pytest.fixture
def query():
  sink = AgentQuerySink(SinkModel(id=1, type=AGENT_QUERY_SINK_TYPE, config={"agent": 5}))
  job = JobModel(id=7, type=AGENT_QUERY_JOB_TYPE, timeout_seconds=60)
  (submit,) = AgentManager._bind_tools((SUBMIT_QUERY_RESULT_TOOL,))
  return sink, job, submit


@pytest.mark.parametrize(
  "choice, budget, expected",
  [
    ("auto", 1, "max_model_calls"),
    ("required", 5, "completed"),
    (NamedToolChoice(tool=SUBMIT_QUERY_RESULT_TOOL), 5, "completed"),
  ],
)
async def test_query_uses_last_success_in_declaration_order(
  monkeypatch, query, choice, budget, expected
):
  sink, job, submit = query
  done = asyncio.Event()

  async def reverse(input):
    if input.answer == "one":
      await asyncio.wait_for(done.wait(), timeout=3)
    result = await agent_query.submit_query_result(input)
    done.set()
    return result

  reply = AssistantMessage(
    tool_calls=(_submit("first", "one"), _submit("second", "two"), _submit("bad", ""))
  )
  thread = make_thread(
    (replace(submit, handler=reverse),), budget=budget, tool_choice=choice
  )
  monkeypatch.setattr(AgentManager, "create_thread", AsyncMock(return_value=thread))
  chat = script_model(monkeypatch, reply)
  monkeypatch.setattr(agent_query, "emit_event", Mock(side_effect=RuntimeError("offline")))
  await sink.execute(job, "question")
  chat.assert_awaited_once()
  assert job.state == {
    "result": {"answer": "two", "references": []},
    "termination": expected,
  }


@pytest.mark.parametrize("committed", [False, True])
async def test_query_cancellation_keeps_only_closed_batches(monkeypatch, query, committed):
  sink, job, submit = query
  ready = asyncio.Event()

  async def pause(input):
    if input.answer == "incomplete":
      ready.set()
      await asyncio.Event().wait()
    return await agent_query.submit_query_result(input)

  async def chat(cls, model, messages, *args):
    if messages[-1].type == "tool_result":
      ready.set()
      await asyncio.Event().wait()
    calls = [_submit("first", "answer")]
    if not committed:
      calls.append(_submit("pending", "incomplete"))
    return AssistantMessage(tool_calls=tuple(calls))

  install_agent(monkeypatch, chat, tools=(replace(submit, handler=pause),))

  task = asyncio.create_task(sink.execute(job, "question"))
  await asyncio.wait_for(ready.wait(), timeout=3)
  task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert job.state == (
    {"result": {"answer": "answer", "references": []}} if committed else {}
  )


@pytest.mark.parametrize(
  "configured,choice",
  [(True, "auto"), (False, None), (True, "none"), (True, NamedToolChoice(tool="retrieve"))],
)
async def test_query_requires_a_successful_submission(
  monkeypatch, query, configured, choice
):
  sink, job, submit = query
  thread = make_thread((submit,) if configured else (), tool_choice=choice)
  monkeypatch.setattr(AgentManager, "create_thread", AsyncMock(return_value=thread))
  chat = script_model(monkeypatch, AssistantMessage(content="Not submitted"))
  with pytest.raises(AgentQueryResultMissingError, match="submit_query_result"):
    await sink.execute(job, "question")
  if choice == "auto":
    chat.assert_awaited_once()
    assert job.state == {"termination": "completed"}
  else:
    chat.assert_not_awaited()
    assert job.state == {}
