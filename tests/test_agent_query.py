"""Query jobs accept only results from complete, persisted tool batches."""

import asyncio

import pytest

from app.business.sink.agent_query import (
  AGENT_QUERY_JOB_TYPE,
  AGENT_QUERY_SINK_TYPE,
  SUBMIT_QUERY_RESULT_TOOL,
  AgentQueryResultMissingError,
  AgentQuerySink,
)
from inkcre_core.business.agent import AgentExtension
from inkcre_core.schemas.ai import AssistantMessage, ToolCall, ToolResult
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.sink import SinkModel
from tests.agent.runtime import install_agent


def _submit(key: str, answer: str) -> ToolCall:
  return ToolCall(id=key, tool=SUBMIT_QUERY_RESULT_TOOL, arguments={"answer": answer})


@pytest.fixture
def query():
  sink = AgentQuerySink(SinkModel(id=1, type=AGENT_QUERY_SINK_TYPE, config={"agent": 5}))
  job = JobModel(id=7, type=AGENT_QUERY_JOB_TYPE, timeout_seconds=60)
  return sink, job


def test_query_uses_last_success_in_declaration_order(monkeypatch, async_runner, query):
  sink, job = query
  done = asyncio.Event()

  class Reverse(AgentExtension):
    async def before_tool_call(self, thread, call):
      if call.id == "first":
        await asyncio.wait_for(done.wait(), timeout=3)

    def after_tool_call(self, thread, call, result):
      if call.id == "bad":
        return ToolResult(
          tool_call_id=call.id, content={"answer": "masked", "references": []}
        )
      return None

    def on_event(self, thread, event):
      if event.type == "tool_execution_end" and event.tool_call.id == "second":
        done.set()

  async def chat(cls, *args):
    return AssistantMessage(
      tool_calls=(_submit("first", "one"), _submit("second", "two"), _submit("bad", ""))
    )

  install_agent(
    monkeypatch, chat, tools=(SUBMIT_QUERY_RESULT_TOOL,), budget=1, extensions=(Reverse(),)
  )
  async_runner.run(sink.execute(job, "question"))
  assert job.state == {
    "result": {"answer": "two", "references": []},
    "termination": "max_model_calls",
  }


@pytest.mark.parametrize("committed", [False, True])
def test_query_cancellation_keeps_only_closed_batches(
  monkeypatch, async_runner, query, committed
):
  sink, job = query
  ready = asyncio.Event()

  class Pause(AgentExtension):
    def on_event(self, thread, event):
      if not committed and event.type == "tool_execution_end":
        ready.set()

    async def before_tool_call(self, thread, call):
      if call.id == "pending":
        await asyncio.Event().wait()

  async def chat(cls, model, messages, *args):
    if messages[-1].type == "tool_result":
      ready.set()
      await asyncio.Event().wait()
    calls = [_submit("first", "answer")]
    if not committed:
      calls.append(_submit("pending", "incomplete"))
    return AssistantMessage(tool_calls=tuple(calls))

  install_agent(monkeypatch, chat, tools=(SUBMIT_QUERY_RESULT_TOOL,), extensions=(Pause(),))

  async def scenario():
    task = asyncio.create_task(sink.execute(job, "question"))
    await asyncio.wait_for(ready.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task

  async_runner.run(scenario())
  assert job.state == (
    {"result": {"answer": "answer", "references": []}} if committed else {}
  )


def test_query_requires_a_successful_submission(monkeypatch, async_runner, query):
  sink, job = query

  async def chat(cls, *args):
    return AssistantMessage(content="Not submitted")

  install_agent(monkeypatch, chat, tools=(SUBMIT_QUERY_RESULT_TOOL,))
  with pytest.raises(AgentQueryResultMissingError):
    async_runner.run(sink.execute(job, "question"))
  assert job.state == {"termination": "completed"}


def test_query_keeps_committed_result_without_any_events(monkeypatch, async_runner, query):
  from unittest.mock import AsyncMock, Mock
  from app.business.sink import agent_query
  from inkcre_core.business.agent import Thread

  sink, job = query

  async def chat(cls, *args):
    return AssistantMessage(tool_calls=(_submit("result", "answer"),))

  install_agent(monkeypatch, chat, tools=(SUBMIT_QUERY_RESULT_TOOL,), budget=1)
  monkeypatch.setattr(Thread, "_emit", AsyncMock())
  record = Mock(side_effect=RuntimeError("metadata unavailable"))
  monkeypatch.setattr(agent_query, "emit_event", record)
  async_runner.run(sink.execute(job, "question"))
  record.assert_called_once()
  assert job.state == {
    "result": {"answer": "answer", "references": []},
    "termination": "max_model_calls",
  }
