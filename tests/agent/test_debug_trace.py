"""Development traces preserve real Turn outcomes and tool feedback."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
from unittest.mock import AsyncMock

import pydantic
import pytest

from inkcre_core.business.agent import (
  BoundAgentTool,
  TurnTermination,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AssistantMessage,
  FunctionTool,
  ToolCall,
  UserMessage,
  TextContentPart,
)
from inkcre_core.schemas.ai.chat import AssistantContinuation
from inkcre_core import Core, CoreOptions, current_core
from inkcre_core.libs.obsrv.log_record import TRACE_ID
from tests.agent.runtime import make_thread


@asynccontextmanager
async def debug_trace():
  core = Core(current_core().engine, options=CoreOptions(agent_debug=True))
  with core.bind():
    try:
      yield
    finally:
      await core.aclose()


class _Input(pydantic.BaseModel):
  value: int


@pytest.mark.parametrize("budget", [1, 2])
async def test_trace_retains_tool_errors_and_actual_budget_outcome(
  monkeypatch, caplog, budget
):
  caplog.set_level(logging.INFO, logger="inkcre")
  invoked = []

  async def handler(input):
    invoked.append(input.value)
    raise ValueError("diagnostic tool failure")

  request = AssistantMessage(
    continuation=AssistantContinuation(
      dialect="test", items=({"encrypted_content": "private-continuation"},)
    ),
    tool_calls=(
      ToolCall(id="bad-input", tool="sample", arguments={"value": "invalid"}),
      ToolCall(id="failure", tool="sample", arguments={"value": 7}),
    ),
  )
  monkeypatch.setattr(
    AIManager,
    "chat",
    AsyncMock(side_effect=[request, AssistantMessage(content="finished")]),
  )

  tool = BoundAgentTool(
    definition=FunctionTool(
      id="sample", description="sample", input_schema=_Input.model_json_schema()
    ),
    input_model=_Input,
    handler=handler,
  )
  async with debug_trace():
    thread = await make_thread((tool,), budget=budget)
    token = TRACE_ID.set("job.debug-example")
    try:
      outcome = await thread.start_turn(
        UserMessage(content=(TextContentPart(text="input"),))
      )
    finally:
      TRACE_ID.reset(token)
  ident = str(thread.id)
  assert invoked == [7]
  assert "private-continuation" not in caplog.text
  assert outcome == (
    TurnTermination.MAX_MODEL_CALLS if budget == 1 else TurnTermination.COMPLETED
  )
  events = [
    json.loads(r.getMessage()) for r in caplog.records if r.name == "inkcre.agent.debug"
  ]
  assert all(
    e["thread_id"] == ident and e["trace_id"] == "job.debug-example" for e in events
  )
  finished = [e for e in events if e["event"] == "agent.tool.completed"]
  assert {e["result"]["tool_call_id"] for e in finished} == {"bad-input", "failure"}
  assert all(e["result"]["is_error"] for e in finished)
  assert any(e.get("error") == "diagnostic tool failure" for e in events)
  assert events[-1]["outcome"] == outcome
  assert events[-1]["model_calls"] == budget


async def test_trace_records_cancellation_without_turn_recovery(monkeypatch, caplog):
  caplog.set_level(logging.INFO, logger="inkcre")

  entered = asyncio.Event()

  async def chat(cls, *args):
    entered.set()
    await asyncio.Event().wait()

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
  async with debug_trace():
    thread = await make_thread((), tool_choice=None, budget=2)
    task = thread.start_turn(UserMessage(content=(TextContentPart(text="input"),)))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
  events = [
    json.loads(r.getMessage()) for r in caplog.records if r.name == "inkcre.agent.debug"
  ]
  assert events[-1]["outcome"] == "cancelled"
  assert events[-1]["model_calls"] == 1


async def test_debug_disabled_and_broken_destination_do_not_raise(monkeypatch):
  import uuid
  from inkcre_core.business.agent.debug import trace
  from inkcre_core.libs.obsrv.main import get_logger

  core = current_core()
  monkeypatch.setattr(core, "debug_writer", None)
  monkeypatch.setattr(core, "options", replace(core.options, agent_debug=False))

  def broken_destination(*args, **kwargs):
    raise OSError("destination unavailable")

  trace("example", uuid.uuid4(), unsupported=object())
  assert core.debug_writer is None
  monkeypatch.setattr(core, "options", replace(core.options, agent_debug=True))
  trace("example", uuid.uuid4(), unsupported=object())
  monkeypatch.setattr(get_logger().getChild("agent.debug"), "info", broken_destination)
  trace("example", uuid.uuid4(), value="valid payload")
  writer = current_core().debug_writer
  assert writer is not None
  await writer.flush()


async def test_turn_does_not_wait_for_a_stalled_debug_destination(monkeypatch):
  import threading
  from inkcre_core.business.agent import debug

  entered = threading.Event()
  release = threading.Event()
  delivered = []

  def blocked(event, thread_id, payload):
    entered.set()
    release.wait(timeout=5)
    delivered.append(event)

  async def chat(cls, *args):
    assert await asyncio.to_thread(entered.wait, 2)
    return AssistantMessage(content="done")

  monkeypatch.setattr(debug, "_emit", blocked)
  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async with debug_trace():
    thread = await make_thread((), tool_choice=None, budget=1)
    try:
      turn = thread.start_turn(UserMessage(content=(TextContentPart(text="input"),)))
      assert await asyncio.wait_for(turn, 2) == TurnTermination.COMPLETED
      assert not delivered
    finally:
      release.set()
  assert "agent.turn.finished" in delivered
