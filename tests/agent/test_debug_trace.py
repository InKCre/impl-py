"""Development traces preserve real Turn outcomes and tool feedback."""

import asyncio
import json
import logging

import pydantic
import pytest

from inkcre_core.business.agent import (
  BoundAgentTool,
  InMemoryThreadPersistenceBackend,
  Thread,
  ThreadState,
  TurnTermination,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AssistantMessage,
  FunctionTool,
  SystemMessage,
  ToolCall,
  UserMessage,
  TextContentPart,
)
from inkcre_core.schemas.ai.chat import AssistantContinuation
from dataclasses import replace
from inkcre_core import current_core
from inkcre_core.libs.obsrv.log_record import TRACE_ID


class _Input(pydantic.BaseModel):
  value: int


@pytest.mark.parametrize("budget", [1, 2])
def test_trace_retains_tool_errors_and_actual_budget_outcome(monkeypatch, caplog, budget):
  monkeypatch.setattr(
    current_core(), "options", replace(current_core().options, agent_debug=True)
  )
  caplog.set_level(logging.INFO, logger="inkcre")
  invoked = []

  async def handler(input):
    invoked.append(input.value)
    raise ValueError("diagnostic tool failure")

  calls = 0

  async def chat(cls, *args):
    nonlocal calls
    calls += 1
    if calls == 1:
      return AssistantMessage(
        continuation=AssistantContinuation(
          dialect="test", items=({"encrypted_content": "private-continuation"},)
        ),
        tool_calls=(
          ToolCall(id="bad-input", tool="sample", arguments={"value": "invalid"}),
          ToolCall(id="failure", tool="sample", arguments={"value": 7}),
        ),
      )
    return AssistantMessage(content="finished")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def run():
    backend = InMemoryThreadPersistenceBackend()
    tool = BoundAgentTool(
      definition=FunctionTool(
        id="sample", description="sample", input_schema=_Input.model_json_schema()
      ),
      input_model=_Input,
      handler=handler,
    )
    ident, state = await backend.create(
      ThreadState(
        model=1,
        tools=(tool.definition,),
        tool_choice="auto",
        max_model_calls_per_turn=budget,
        messages=(SystemMessage(content="system"),),
      )
    )
    thread = Thread(ident, state, backend, (tool,))
    token = TRACE_ID.set("job.debug-example")
    try:
      outcome = await thread.start_turn(
        UserMessage(content=(TextContentPart(text="input"),))
      )
    finally:
      TRACE_ID.reset(token)
    return outcome, str(ident)

  outcome, ident = asyncio.run(run())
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


def test_trace_records_cancellation_without_turn_recovery(monkeypatch, caplog):
  monkeypatch.setattr(
    current_core(), "options", replace(current_core().options, agent_debug=True)
  )
  caplog.set_level(logging.INFO, logger="inkcre")

  async def run():
    entered = asyncio.Event()

    async def chat(cls, *args):
      entered.set()
      await asyncio.Event().wait()

    monkeypatch.setattr(AIManager, "chat", classmethod(chat))
    backend = InMemoryThreadPersistenceBackend()
    ident, state = await backend.create(
      ThreadState(
        model=1, tools=(), tool_choice=None, max_model_calls_per_turn=2, messages=()
      )
    )
    thread = Thread(ident, state, backend, ())
    task = thread.start_turn(UserMessage(content=(TextContentPart(text="input"),)))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task

  asyncio.run(run())
  events = [
    json.loads(r.getMessage()) for r in caplog.records if r.name == "inkcre.agent.debug"
  ]
  assert events[-1]["outcome"] == "cancelled"
  assert events[-1]["model_calls"] == 1


def test_debug_disabled_and_broken_destination_do_not_raise(monkeypatch):
  import uuid
  from inkcre_core.business.agent.debug import trace
  from inkcre_core.libs.obsrv.main import get_logger

  core = current_core()
  monkeypatch.setattr(core, "debug_writer", None)
  monkeypatch.setattr(core, "options", replace(core.options, agent_debug=False))

  def broken_destination(*args, **kwargs):
    raise OSError("destination unavailable")

  async def run():
    trace("example", uuid.uuid4(), unsupported=object())
    assert core.debug_writer is None
    monkeypatch.setattr(core, "options", replace(core.options, agent_debug=True))
    trace("example", uuid.uuid4(), unsupported=object())
    monkeypatch.setattr(get_logger().getChild("agent.debug"), "info", broken_destination)
    trace("example", uuid.uuid4(), value="valid payload")
    writer = current_core().debug_writer
    assert writer is not None
    await writer.flush()

  asyncio.run(run())


def test_turn_does_not_wait_for_a_stalled_debug_destination(monkeypatch):
  import threading
  from inkcre_core.business.agent import debug

  monkeypatch.setattr(
    current_core(), "options", replace(current_core().options, agent_debug=True)
  )
  monkeypatch.setattr(current_core(), "debug_writer", None)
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

  async def run():
    backend = InMemoryThreadPersistenceBackend()
    ident, state = await backend.create(
      ThreadState(
        model=1,
        tools=(),
        tool_choice=None,
        max_model_calls_per_turn=1,
        messages=(SystemMessage(content="system"),),
      )
    )
    thread = Thread(ident, state, backend, ())
    try:
      turn = thread.start_turn(UserMessage(content=(TextContentPart(text="input"),)))
      assert await asyncio.wait_for(turn, 2) == TurnTermination.COMPLETED
      assert not delivered
    finally:
      release.set()

  asyncio.run(run())
  assert delivered == [
    "agent.turn.started",
    "agent.model.started",
    "agent.model.completed",
    "agent.turn.finished",
  ]
