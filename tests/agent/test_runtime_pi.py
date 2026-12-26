"""Offline tests for Pi-inspired Agent runtime capabilities."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pydantic
import pytest

from inkcre_core.business.agent import (
  AgentEvent,
  AgentExtension,
  AgentRuntimeConfig,
  BeforeToolCallDecision,
  BoundAgentTool,
  BranchSummaryEntry,
  CompactionConfig,
  CompactionEntry,
  CompactionOverride,
  CustomEntry,
  InMemoryThreadPersistenceBackend,
  READ_TOOL_OUTPUT_TOOL,
  Thread,
  ThreadState,
  ToolExecutionError,
  ToolOutputTruncationConfig,
  TurnTermination,
  build_llm_messages,
  estimate_text_tokens,
)
from inkcre_core.business.agent.compaction import (
  CompactionPlan,
  estimate_messages_tokens,
  select_compaction_cut,
  summarize_branch,
  summarize_for_compaction,
)
from inkcre_core.business.agent.session import entries_from_messages
from inkcre_core.business.agent.truncation import truncate_tool_result
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AssistantMessage,
  AudioContentPart,
  FunctionTool,
  ImageContentPart,
  NamedToolChoice,
  SystemMessage,
  TextContentPart,
  ToolCall,
  ToolResult,
  ToolResultMessage,
  UserMessage,
  VideoContentPart,
)


class _TextInput(pydantic.BaseModel):
  value: str = ""


def _tool(
  name: str,
  handler,
  *,
  truncate_output: bool = True,
) -> BoundAgentTool:
  return BoundAgentTool(
    definition=FunctionTool(
      id=name,
      description=name,
      input_schema=_TextInput.model_json_schema(),
    ),
    input_model=_TextInput,
    handler=handler,
    truncate_output=truncate_output,
  )


def _user(text: str) -> UserMessage:
  return UserMessage(content=(TextContentPart(text=text),))


async def _make_thread(  # noqa: PLR0913
  tools: tuple[BoundAgentTool, ...],
  *,
  runtime: AgentRuntimeConfig | None = None,
  budget: int = 10,
  tool_choice="auto",
  context_window_tokens: int | None = None,
  backend: InMemoryThreadPersistenceBackend | None = None,
) -> Thread:
  backend = backend or InMemoryThreadPersistenceBackend()
  ident, state = await backend.create(
    ThreadState(
      model=1,
      tools=tuple(t.definition for t in tools),
      tool_choice=tool_choice,
      max_model_calls_per_turn=budget,
      context_window_tokens=context_window_tokens,
      messages=(SystemMessage(content="system"),),
    )
  )
  return Thread(ident, state, backend, tools, runtime=runtime)


def test_tool_output_truncation_and_lossless_pagination(monkeypatch, async_runner):
  long_lines = [f"line-{i:04d} " + ("x" * 90) for i in range(250)]
  full_text = "\n".join(long_lines) + "\nTAIL-MARKER"
  assert len(full_text) > 8_000

  seen_tools_per_step: list[list[str]] = []
  recovered_pages: list[str] = []
  next_offset = 0

  async def emit_long(input: _TextInput):
    return {"payload": full_text, "tag": input.value}

  async def emit_short(input: _TextInput):
    return {"ok": True, "tag": input.value}

  step = 0

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal step, next_offset
    step += 1
    seen_tools_per_step.append([t.id for t in tools])
    if step == 1:
      return AssistantMessage(
        tool_calls=(
          ToolCall(id="c1", tool="emit_long", arguments={"value": "a"}),
          ToolCall(id="c2", tool="emit_short", arguments={"value": "b"}),
        )
      )
    last = messages[-1]
    assert isinstance(last, ToolResultMessage)
    if step == 2:
      long_res = next(r for r in last.results if r.tool_call_id == "c1")
      short_res = next(r for r in last.results if r.tool_call_id == "c2")
      assert short_res.content == {"ok": True, "tag": "b"}
      assert isinstance(long_res.content, dict)
      assert long_res.content["truncated"] is True
      assert "mode" not in long_res.content
      assert long_res.content["offset"] == 0
      assert long_res.content["has_more"] is True
      next_offset = long_res.content["next_offset"]
      assert next_offset == long_res.content["returned_chars"]
      assert READ_TOOL_OUTPUT_TOOL in seen_tools_per_step[-1]
      assert isinstance(long_res.content["content"], str)
      recovered_pages.append(long_res.content["content"])
      return AssistantMessage(
        tool_calls=(
          ToolCall(
            id="read-1",
            tool=READ_TOOL_OUTPUT_TOOL,
            arguments={
              "output_id": long_res.content["output_id"],
              "offset": long_res.content["next_offset"],
            },
          ),
        )
      )
    page = last.results[0].content
    assert isinstance(page, dict)
    assert isinstance(page["content"], str)
    assert page["offset"] == next_offset
    next_offset += len(page["content"])
    assert page["next_offset"] == next_offset
    total_chars = page["total_chars"]
    assert isinstance(total_chars, int)
    assert page["has_more"] == (next_offset < total_chars)
    recovered_pages.append(page["content"])
    if page["has_more"]:
      return AssistantMessage(
        tool_calls=(
          ToolCall(
            id=f"read-{step}",
            tool=READ_TOOL_OUTPUT_TOOL,
            arguments={"output_id": page["output_id"], "offset": page["next_offset"]},
          ),
        )
      )
    return AssistantMessage(content="all read")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(
      (_tool("emit_long", emit_long), _tool("emit_short", emit_short)),
      runtime=AgentRuntimeConfig(
        truncation=ToolOutputTruncationConfig(max_chars=4_000, max_lines=60)
      ),
    )
    outcome = await thread.start_turn(_user("go"))
    assert outcome == TurnTermination.COMPLETED
    assert READ_TOOL_OUTPUT_TOOL not in seen_tools_per_step[0]
    assert READ_TOOL_OUTPUT_TOOL in seen_tools_per_step[1]
    reconstructed = json.loads("".join(recovered_pages))
    assert reconstructed == {"payload": full_text, "tag": "a"}

  async_runner.run(scenario())


def test_tool_output_truncation_head_opt_out_and_unknown_id(monkeypatch, async_runner):
  async def head_tool(input: _TextInput):
    return "\n".join(f"log-{i:03d}" for i in range(250))

  async def raw_tool(input: _TextInput):
    return "Z" * 10_000

  calls = 0

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal calls
    calls += 1
    if calls == 1:
      return AssistantMessage(
        tool_calls=(
          ToolCall(id="t1", tool="head_tool", arguments={"value": "1"}),
          ToolCall(id="t2", tool="raw_tool", arguments={"value": "2"}),
        )
      )
    if calls == 2:
      last = messages[-1]
      assert isinstance(last, ToolResultMessage)
      head_res = next(r for r in last.results if r.tool_call_id == "t1")
      raw_res = next(r for r in last.results if r.tool_call_id == "t2")
      assert isinstance(head_res.content, dict)
      assert isinstance(head_res.content["content"], str)
      assert "log-249" not in head_res.content["content"]
      assert head_res.content["content"].startswith("log-000")
      assert raw_res.content == "Z" * 10_000
      return AssistantMessage(
        tool_calls=(
          ToolCall(
            id="bad-read",
            tool=READ_TOOL_OUTPUT_TOOL,
            arguments={"output_id": "out_999", "offset": 0},
          ),
        )
      )
    last = messages[-1]
    assert isinstance(last, ToolResultMessage)
    err_content = last.results[0].content
    assert last.results[0].is_error is True
    assert isinstance(err_content, dict)
    assert err_content["error"] == "unknown_output_id"
    return AssistantMessage(content="done")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(
      (
        _tool("head_tool", head_tool),
        _tool("raw_tool", raw_tool, truncate_output=False),
      ),
      runtime=AgentRuntimeConfig(
        truncation=ToolOutputTruncationConfig(max_chars=8_000, max_lines=50)
      ),
    )
    assert await thread.start_turn(_user("check")) == TurnTermination.COMPLETED

  async_runner.run(scenario())


@pytest.mark.parametrize("marker", ["note", "branch"])
def test_saved_marker_for_replay_and_next_compaction(marker):
  note = CustomEntry(id="note", custom_type="annotation")
  branch = BranchSummaryEntry(
    id="branch", parent_id=note.id, from_entry_id="fork", summary="kept"
  )
  (user,) = entries_from_messages([_user("before")], start_parent_id=branch.id)
  summary = CompactionEntry(
    id="summary",
    parent_id=user.id,
    first_kept_entry_id=marker,
    summary="prior",
    tokens_before=20,
    compacted_count=1,
  )
  (tail,) = entries_from_messages([_user("after")], start_parent_id=summary.id)
  entries = (note, branch, user, summary, tail)
  assert build_llm_messages(entries, None) == (
    _user("[Context Compaction Summary]\n\nprior"),
    _user("[Branch Summary from fork]\n\nkept"),
    user.message,
    tail.message,
  )
  plan = select_compaction_cut(
    entries, None, keep_recent_tokens=1, min_messages_to_compact=2
  )
  if marker == "note":
    assert plan is None
  else:
    assert plan is not None and plan.entries_to_summarize == (branch, user)
    assert plan.first_kept_entry_id == tail.id


@pytest.mark.parametrize("context_window_tokens", [2_048, None])
def test_auto_and_manual_compaction_preserve_tool_pairs_and_history(
  monkeypatch, async_runner, context_window_tokens
):
  assert estimate_text_tokens("你好世界hello") > 2
  seen_prompts: list[tuple] = []
  compaction_calls = 0

  async def echo_tool(input: _TextInput):
    return {"echo": input.value * 750}

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal compaction_calls
    if not tools and tool_choice is None and isinstance(messages[0], SystemMessage):
      if "compaction assistant" in messages[0].content:
        compaction_calls += 1
        return AssistantMessage(content=f"SUMMARY-{compaction_calls}: kept facts")
    seen_prompts.append(tuple(messages))
    step_idx = len(seen_prompts)
    if step_idx <= 4:
      return AssistantMessage(
        tool_calls=(
          ToolCall(id=f"call-{step_idx}", tool="echo", arguments={"value": "abc"}),
        )
      )
    return AssistantMessage(content="finished")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    events = []
    thread = await _make_thread(
      (_tool("echo", echo_tool),),
      context_window_tokens=context_window_tokens,
      runtime=AgentRuntimeConfig(
        truncation=ToolOutputTruncationConfig(enabled=False),
        compaction=CompactionConfig(
          enabled=True,
          keep_recent_tokens=300,
          min_messages_to_compact=2,
        ),
      ),
    )
    thread.subscribe(lambda ev: events.append(ev))
    initial = "start " * 90_000 if context_window_tokens is None else "start"
    outcome = await thread.start_turn(_user(initial))
    assert outcome == TurnTermination.COMPLETED
    assert thread.context_window_tokens == context_window_tokens
    if context_window_tokens is None:
      assert compaction_calls == 0
      assert not any(isinstance(e, CompactionEntry) for e in thread.entries)
    else:
      assert compaction_calls >= 1
      assert any(isinstance(e, CompactionEntry) for e in thread.entries)
      assert any(e.type == "compaction_end" and e.compacted for e in events)
      llm_view = build_llm_messages(thread.entries, thread.leaf_id)
      assert isinstance(llm_view[0], SystemMessage)
      assert isinstance(llm_view[1], UserMessage)
      assert isinstance(llm_view[1].content[0], TextContentPart)
      assert "[Context Compaction Summary]" in llm_view[1].content[0].text
      assert not isinstance(llm_view[2], ToolResultMessage)

    assert any(
      isinstance(m, ToolResultMessage) and m.results[0].tool_call_id == "call-1"
      for m in thread.messages
    )
    manual = await thread.compact(
      custom_instructions="Keep call-4", min_messages_to_compact=1
    )
    assert manual is not None
    assert manual.summary == f"SUMMARY-{compaction_calls}: kept facts"
    assert manual.details["tools_used"] == ["echo"]

  async_runner.run(scenario())


def test_session_tree_branching_custom_entries_and_fork(monkeypatch, async_runner):
  async def chat(cls, model, messages, tools, tool_choice):
    if not tools and tool_choice is None and "branch summarization" in messages[0].content:
      return AssistantMessage(content="ABANDONED-BRANCH-SUMMARY")
    last = messages[-1]
    assert isinstance(last, UserMessage)
    assert isinstance(last.content[0], TextContentPart)
    return AssistantMessage(content=f"reply:{last.content[0].text}")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(())
    await thread.start_turn(_user("first"))
    custom = await thread.append_custom("ui.state", {"tab": 1})
    assert isinstance(custom, CustomEntry)
    branch_point = thread.leaf_id
    assert branch_point is not None

    await thread.start_turn(_user("abandoned-path"))
    assert "reply:abandoned-path" in [
      m.content for m in thread.messages if isinstance(m, AssistantMessage)
    ]

    await thread.branch(branch_point, summarize_abandoned=True)
    assert any(isinstance(e, BranchSummaryEntry) for e in thread.get_branch())
    llm_view = build_llm_messages(thread.entries, thread.leaf_id)
    assert not any(
      isinstance(m, AssistantMessage) and m.content == "reply:abandoned-path"
      for m in llm_view
    )
    assert any(
      isinstance(m, UserMessage)
      and isinstance(m.content[0], TextContentPart)
      and "[Branch Summary from" in m.content[0].text
      and "ABANDONED-BRANCH-SUMMARY" in m.content[0].text
      for m in llm_view
    )

    forked = await thread.fork()
    assert forked.id != thread.id
    assert len(forked.get_branch()) == len(thread.get_branch())

  async_runner.run(scenario())


def test_steering_followup_abort_and_extension_hooks(monkeypatch, async_runner):
  ended = []
  committed = []

  class _Hook(AgentExtension):
    def __init__(self) -> None:
      self.events: list[str] = []

    def before_agent_start(self, thread, message):
      return _user(message.content[0].text + " [rewritten]")

    def before_tool_call(self, thread, call):
      if call.tool == "blocked":
        return BeforeToolCallDecision(action="block", error={"reason": "denied"})
      if call.tool == "echo":
        return BeforeToolCallDecision(action="modify", arguments={"value": "modified"})
      return None

    def after_tool_call(self, thread, call, result):
      if call.tool == "echo" and not result.is_error:
        return ToolResult(
          tool_call_id=result.tool_call_id, content={"seen": result.content}
        )
      return None

    def before_compact(self, thread, plan):
      return CompactionOverride(cancel=True)

    def on_event(self, thread, event):
      self.events.append(event.type)
      if event.type == "tool_execution_end":
        ended.append(event.tool_call)
      if event.type == "turn_end":
        committed.append(event)

  hook = _Hook()
  calls = 0

  async def echo(input: _TextInput):
    return {"arg": input.value}

  async def blocked(input: _TextInput):
    raise AssertionError("blocked tool must not execute")

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal calls
    calls += 1
    if calls == 1:
      return AssistantMessage(
        tool_calls=(
          ToolCall(id="e1", tool="echo", arguments={"value": "orig"}),
          ToolCall(id="b1", tool="blocked", arguments={"value": "x"}),
        )
      )
    if calls == 2:
      return AssistantMessage(content="step2")
    if calls == 3:
      return AssistantMessage(content="steered-done")
    return AssistantMessage(content="followup-done")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(
      (_tool("echo", echo), _tool("blocked", blocked)),
      runtime=AgentRuntimeConfig(
        steering_mode="one-at-a-time",
        follow_up_mode="all",
        extensions=(hook,),
      ),
    )
    thread.steer(_user("steer-1"))
    thread.follow_up(_user("follow-1"))
    thread.follow_up(_user("follow-2"))
    outcome = await thread.start_turn(_user("hello"))
    assert outcome == TurnTermination.COMPLETED
    assert calls == 3
    user_texts = [
      m.content[0].text
      for m in thread.messages
      if isinstance(m, UserMessage) and isinstance(m.content[0], TextContentPart)
    ]
    assert user_texts == ["hello [rewritten]", "steer-1", "follow-1", "follow-2"]
    tool_msg = next(m for m in thread.messages if isinstance(m, ToolResultMessage))
    by_id = {r.tool_call_id: r for r in tool_msg.results}
    assert by_id["e1"].content == {"seen": {"arg": "modified"}}
    assert by_id["b1"].is_error and by_id["b1"].content == {"reason": "denied"}
    original = next(m for m in thread.messages if isinstance(m, AssistantMessage))
    assert original.tool_calls[0].arguments == {"value": "orig"}
    assert next(call for call in ended if call.id == "e1").arguments == {
      "value": "modified"
    }
    assert "tool_executions" not in committed[0].model_dump()
    echo_call, blocked_call = committed[0].tool_executions
    assert echo_call.successful_input == _TextInput(value="modified")
    assert echo_call.result == by_id["e1"]
    assert blocked_call.successful_input is None
    assert "agent_start" in hook.events and "agent_end" in hook.events
    assert await thread.compact(min_messages_to_compact=1) is None

  async_runner.run(scenario())


def test_each_subscription_owns_only_its_delivery(monkeypatch, async_runner):
  from inkcre_core.business.agent import thread as agent_thread

  async def chat(cls, *args):
    return AssistantMessage(content="saved")

  build = Mock(side_effect=ValueError("invalid metadata"))
  monkeypatch.setattr(agent_thread, "MessageEndEvent", build)
  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(())
    events = []
    first = thread.subscribe(events.append)
    second = thread.subscribe(events.append)
    first()
    first()
    assert await thread.start_turn(_user("run")) == TurnTermination.COMPLETED
    assert [event.type for event in events] == [
      "agent_start",
      "turn_start",
      "message_start",
      "turn_end",
      "agent_end",
    ]
    second()
    assert await thread.start_turn(_user("again")) == TurnTermination.COMPLETED
    build.assert_called_once()

  async_runner.run(scenario())


def test_event_payloads_are_private_to_each_observer(monkeypatch, async_runner):
  seen = []
  committed = []

  async def chat(cls, *args):
    return AssistantMessage(
      tool_calls=(ToolCall(id="e", tool="echo", arguments={"value": "original"}),)
    )

  async def echo(input: _TextInput):
    return {"values": [input.value]}

  def mutate(event):
    if event.type == "message_end":
      event.message.tool_calls[0].arguments.clear()
    elif event.type == "tool_execution_start":
      event.tool_call.arguments["value"] = "changed"
    elif event.type == "tool_execution_end":
      event.result.content["values"].clear()
    elif event.type == "turn_end":
      event.tool_executions[0].successful_input.value = "changed"

  class Observe(AgentExtension):
    def on_event(self, thread, event):
      if event.type == "turn_end":
        seen.extend(event.tool_executions)
        event.tool_executions[0].result.content["values"].append("observer")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(
      (_tool("echo", echo),), budget=1, runtime=AgentRuntimeConfig(extensions=(Observe(),))
    )
    thread.subscribe(mutate)
    await thread.start_turn(
      _user("run"), on_step_committed=lambda _, executions: committed.extend(executions)
    )
    message, results = thread.messages[-2:]
    assert isinstance(message, AssistantMessage)
    assert isinstance(results, ToolResultMessage)
    assert message.tool_calls[0].arguments == {"value": "original"}
    assert results.results[0].content == {"values": ["original"]}
    assert (
      seen[0].successful_input
      == committed[0].successful_input
      == _TextInput(value="original")
    )
    assert seen[0].result.content == {"values": ["original", "observer"]}

  async_runner.run(scenario())


def test_full_queue_and_cancelled_extension_cannot_cancel_tools_or_mask_failure(
  monkeypatch, async_runner
):
  class Cancelled(AgentExtension):
    def on_event(self, thread, event):
      raise asyncio.CancelledError

  async def echo(input: _TextInput):
    return "done"

  async def chat(cls, *args):
    return AssistantMessage(tool_calls=(ToolCall(id="e", tool="echo", arguments={}),))

  async def fail(cls, *args):
    raise ValueError("model failed")

  async def scenario():
    thread = await _make_thread(
      (_tool("echo", echo),),
      budget=1,
      runtime=AgentRuntimeConfig(extensions=(Cancelled(),)),
    )
    events: asyncio.Queue[AgentEvent] = asyncio.Queue(maxsize=1)
    thread.subscribe(events.put_nowait)
    monkeypatch.setattr(AIManager, "chat", classmethod(chat))
    assert await thread.start_turn(_user("run")) == TurnTermination.MAX_MODEL_CALLS
    results = thread.messages[-1]
    assert isinstance(results, ToolResultMessage)
    assert results.results[0].content == "done"
    monkeypatch.setattr(AIManager, "chat", classmethod(fail))
    with pytest.raises(ValueError, match="model failed"):
      await thread.start_turn(_user("run"))
    assert events.get_nowait().type == "agent_start"

  async_runner.run(scenario())


def test_legacy_async_observers_are_never_run(monkeypatch, async_runner, caplog):
  async def chat(cls, *args):
    return AssistantMessage(content="done")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
  extension = AgentExtension()
  on_event, listener = AsyncMock(), AsyncMock()
  monkeypatch.setattr(extension, "on_event", on_event)

  async def scenario():
    thread = await _make_thread((), runtime=AgentRuntimeConfig(extensions=(extension,)))
    thread.subscribe(listener)
    events: list[AgentEvent] = []
    thread.subscribe(events.append)
    assert await thread.start_turn(_user("run")) == TurnTermination.COMPLETED
    assert events[-1].type == "agent_end"
    for callback in (listener, on_event):
      callback.assert_not_awaited()
    assert "synchronous" in caplog.text

  async_runner.run(scenario())


def test_abort_does_not_wait_for_consumer_or_cancel_its_future(monkeypatch, async_runner):
  entered = asyncio.Event()

  async def chat(cls, *args):
    entered.set()
    await asyncio.Event().wait()

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(())
    blocked = asyncio.get_running_loop().create_future()
    thread.subscribe(Mock(side_effect=lambda e: blocked if e.type == "agent_end" else None))
    events: asyncio.Queue[AgentEvent] = asyncio.Queue()
    thread.subscribe(events.put_nowait)
    task = thread.start_turn(_user("wait"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert thread.abort()
    with pytest.raises(asyncio.CancelledError):
      await asyncio.wait_for(task, timeout=2)
    assert not blocked.done()
    assert [events.get_nowait().type for _ in range(events.qsize())] == [
      "agent_start",
      "turn_start",
      "message_start",
      "agent_end",
    ]

  async_runner.run(scenario())


@pytest.mark.parametrize(
  ("at", "stored", "outcome"),
  [
    ("agent_start", ["system", "user"], "cancelled"),
    ("message_end", ["system", "user"], "cancelled"),
    ("turn_end", ["system", "user", "assistant"], "cancelled"),
    ("agent_end", ["system", "user", "assistant"], "completed"),
  ],
)
def test_abort_during_synchronous_delivery(monkeypatch, async_runner, at, stored, outcome):
  attempts = []
  endings = []

  class Stop(AgentExtension):
    def on_event(self, thread: Thread, event: AgentEvent) -> None:
      if event.type == at:
        attempts.append(thread.abort())
      if event.type == "agent_end":
        endings.append(event.termination)

  chat = AsyncMock(return_value=AssistantMessage(content="done"))
  monkeypatch.setattr(AIManager, "chat", chat)

  async def scenario():
    thread = await _make_thread((), runtime=AgentRuntimeConfig(extensions=(Stop(),)))
    task = thread.start_turn(_user("run"))
    if outcome == "cancelled":
      with pytest.raises(asyncio.CancelledError):
        await task
    else:
      assert await task == TurnTermination.COMPLETED
    assert attempts == [outcome == "cancelled"]
    assert endings == [outcome]
    assert [message.type for message in thread.messages] == stored
    assert chat.await_count == (0 if at == "agent_start" else 1)

  async_runner.run(scenario())


@pytest.mark.parametrize("subscribed", [False, True])
def test_committed_step_can_stop_follow_up_without_an_observer(
  monkeypatch, async_runner, subscribed
):
  chat = AsyncMock(return_value=AssistantMessage(content="done"))
  monkeypatch.setattr(AIManager, "chat", chat)

  async def scenario():
    thread = await _make_thread(())
    if subscribed:
      thread.subscribe(lambda event: None)
    thread.follow_up(_user("next"))

    def stop(message, executions):
      assert thread.abort()

    with pytest.raises(asyncio.CancelledError):
      await thread.start_turn(_user("run"), on_step_committed=stop)
    chat.assert_awaited_once()
    assert [message.type for message in thread.messages] == ["system", "user", "assistant"]

  async_runner.run(scenario())


def test_json_resolver_head_truncation():
  wrapped = {
    "results": [
      {
        "index": 0,
        "block_id": 1,
        "method": "get_text",
        "result": "OPENING\n" + ("subtitle line\n" * 800) + "TAIL",
      }
    ]
  }
  res, stored = truncate_tool_result(
    "resolver",
    ToolResult(tool_call_id="c1", content=wrapped),
    lambda: "out_1",
    ToolOutputTruncationConfig(max_chars=4_000, max_lines=200),
  )
  assert stored is not None and isinstance(res.content, dict)
  assert isinstance(res.content["returned_chars"], int)
  assert res.content["returned_chars"] > 1_000
  assert "OPENING" in str(res.content["content"])


def test_root_recovery_and_empty_compaction(monkeypatch, async_runner):
  async def scenario():
    backend = InMemoryThreadPersistenceBackend()
    incomplete = AssistantMessage(
      tool_calls=(ToolCall(id="c-root", tool="echo", arguments={}),)
    )
    tid, _ = await backend.create(
      ThreadState(
        model=1,
        tools=(),
        tool_choice=None,
        max_model_calls_per_turn=1,
        messages=(incomplete,),
      )
    )
    recovered = await backend.discard_trailing_incomplete_tool_calls(tid)
    assert recovered.messages == ()

    async def chat(cls, model, messages, tools, tool_choice):
      if not tools and tool_choice is None and "compaction" in messages[0].content:
        return AssistantMessage(content=None)
      return AssistantMessage(content="ok")

    monkeypatch.setattr(AIManager, "chat", classmethod(chat))

    async def echo(input: _TextInput):
      return "A" * 9_000

    thread = await _make_thread(
      (_tool("echo", echo),),
      budget=1,
      runtime=AgentRuntimeConfig(compaction=CompactionConfig(keep_recent_tokens=256)),
    )
    thread.follow_up(_user("queued-after-budget"))
    assert await thread.start_turn(_user("go")) == TurnTermination.MAX_MODEL_CALLS
    # Queued follow-up is preserved when budget is already exhausted.
    assert len(thread._follow_up_queue) == 1

    # Empty compaction summary must not drop messages.
    await thread.start_turn(_user("Must preserve constraint ALPHA " * 70))
    assert await thread.compact(min_messages_to_compact=1) is None
    assert not any(isinstance(e, CompactionEntry) for e in thread.entries)
    assert _user("Must preserve constraint ALPHA " * 70) in thread.messages

  async_runner.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_uncommitted_tool_batch_leaves_no_outputs(monkeypatch, async_runner, cancel):
  started = asyncio.Event()
  spilled = asyncio.Event()
  cancelled = asyncio.Event()
  release = asyncio.Event()
  backend = InMemoryThreadPersistenceBackend()

  class _Broken(AgentExtension):
    async def before_tool_call(self, thread, call):
      if call.tool == "bad":
        await release.wait()
        raise RuntimeError("hook boom")
      return None

  async def slow(input: _TextInput):
    started.set()
    try:
      await asyncio.Event().wait()
    finally:
      cancelled.set()

  async def bad(input: _TextInput):
    raise AssertionError("should not run")

  async def spill(input: _TextInput):
    return "x" * 10_000

  async def chat(cls, *args):
    return AssistantMessage(
      tool_calls=(
        ToolCall(id="spill", tool="spill", arguments={}),
        ToolCall(id="s1", tool="slow", arguments={}),
        ToolCall(id="b1", tool="bad", arguments={}),
      )
    )

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread(
      (_tool("slow", slow), _tool("bad", bad), _tool("spill", spill)),
      runtime=AgentRuntimeConfig(extensions=(_Broken(),)),
      backend=backend,
    )

    def record_spill(event: AgentEvent) -> None:
      if event.type == "tool_execution_end" and event.truncated:
        spilled.set()

    thread.subscribe(record_spill)
    task = thread.start_turn(_user("run"))
    await asyncio.wait_for(spilled.wait(), timeout=3)
    await asyncio.wait_for(started.wait(), timeout=3)
    assert thread.tool_outputs == (await backend.read(thread.id)).tool_outputs == ()
    if cancel:
      assert thread.abort()
      with pytest.raises(asyncio.CancelledError):
        await task
    else:
      release.set()
      with pytest.raises(RuntimeError, match="hook boom"):
        await asyncio.wait_for(task, timeout=3)
    assert cancelled.is_set()
    persisted = await backend.read(thread.id)
    assert persisted.tool_outputs == thread.tool_outputs == ()
    assert [message.type for message in persisted.messages] == ["system", "user"]

  async_runner.run(scenario())


def test_persisted_tool_outputs_reload_refresh_branch_and_fork(monkeypatch, async_runner):
  backend = InMemoryThreadPersistenceBackend()
  full_text = "output" * 100

  async def emit(input: _TextInput):
    await asyncio.sleep(0)
    return full_text + input.value

  async def chat(cls, model, messages, tools, tool_choice):
    user = messages[-1]
    assert isinstance(user, UserMessage)
    part = user.content[0]
    assert isinstance(part, TextContentPart)
    prefix = part.text
    if prefix in ("reloaded", "forked"):
      assert [tool.id for tool in tools] == ["emit", READ_TOOL_OUTPUT_TOOL]
      assert tool_choice == "auto"
      if prefix == "reloaded":
        return AssistantMessage(content="ok")
    else:
      assert [tool.id for tool in tools] == ["emit"]
      assert tool_choice == NamedToolChoice(tool="emit")
    calls = ("first", "second") if prefix == "abandoned" else ("first",)
    return AssistantMessage(
      tool_calls=tuple(
        ToolCall(id=call, tool="emit", arguments={"value": call}) for call in calls
      )
    )

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    tools = (_tool("emit", emit),)
    forced = NamedToolChoice(tool="emit")
    thread = await _make_thread(
      tools,
      backend=backend,
      budget=1,
      tool_choice=forced,
      context_window_tokens=2_048,
      runtime=AgentRuntimeConfig(truncation=ToolOutputTruncationConfig(max_chars=100)),
    )
    root = thread.leaf_id
    assert root is not None
    stale = Thread(thread.id, await backend.read(thread.id), backend, tools)
    await thread.start_turn(_user("abandoned"))
    abandoned = thread.leaf_id
    assert abandoned is not None
    stored = await backend.read(thread.id)
    assert {output.output_id for output in stored.tool_outputs} == {"out_1", "out_2"}
    assert ThreadState.model_validate_json(stored.model_dump_json()) == stored
    reloaded = Thread(thread.id, stored, backend, tools, runtime=thread.runtime)
    for output in stored.tool_outputs:
      page = reloaded.read_tool_output(output_id=output.output_id, offset=100)
      assert isinstance(page, dict)
      assert page["content"] == output.serialized[100:]
    assert stale.tool_outputs == ()
    assert await stale.refresh() == stored
    assert stale.tool_outputs == reloaded.tool_outputs
    assert stale.read_tool_output(output_id="out_1") == reloaded.read_tool_output(
      output_id="out_1"
    )
    await reloaded.start_turn(_user("reloaded"))

    await reloaded.branch(root)
    assert reloaded.tool_outputs == stored.tool_outputs
    with pytest.raises(ToolExecutionError) as unknown:
      reloaded.read_tool_output(output_id="out_1")
    assert unknown.value.content == {
      "error": "unknown_output_id",
      "output_id": "out_1",
      "available_output_ids": [],
    }

    await reloaded.start_turn(_user("active"))
    await reloaded.append_custom("checkpoint")
    forked = await reloaded.fork()
    fork_state = await backend.read(forked.id)
    assert fork_state.context_window_tokens == 2_048
    assert [output.output_id for output in fork_state.tool_outputs] == ["out_3"]
    assert forked.tool_outputs == fork_state.tool_outputs
    page = forked.read_tool_output(output_id="out_3", limit=100)
    assert isinstance(page, dict)
    assert page["content"] == full_text[:100]
    await forked.start_turn(_user("forked"))
    assert [output.output_id for output in forked.tool_outputs] == ["out_3", "out_4"]

    await stale.refresh()
    assert [output.output_id for output in stale.tool_outputs] == [
      "out_1",
      "out_2",
      "out_3",
    ]
    await stale.branch(abandoned)
    with pytest.raises(ToolExecutionError) as hidden:
      stale.read_tool_output(output_id="out_3")
    assert hidden.value.content == {
      "error": "unknown_output_id",
      "output_id": "out_3",
      "available_output_ids": ["out_1", "out_2"],
    }

    before = await backend.read(forked.id)
    with pytest.raises(pydantic.ValidationError, match="tool output IDs must be unique"):
      await backend.append(forked.id, (_user("reject"),), tool_outputs=before.tool_outputs)
    assert await backend.read(forked.id) == before

  async_runner.run(scenario())


@pytest.mark.parametrize("kind", ["compaction", "branch"])
@pytest.mark.parametrize("context_window_tokens", [None, 1_024])
def test_summary_folds_full_transcript_in_order(
  monkeypatch, async_runner, kind, context_window_tokens
):
  arguments = "argument-" * 250
  string_result = "string-result-" * 350
  json_result = {"document": "全文🙂" * 1_100}
  assistant = "assistant text " * 80
  earlier_branch = "earlier branch summary " * 80
  user = "user request " * 250
  entries = (
    BranchSummaryEntry(id="earlier", from_entry_id="other", summary=earlier_branch),
    *entries_from_messages(
      (
        UserMessage(
          content=(
            TextContentPart(text=user),
            ImageContentPart(mime_type="image/png", data=b"image"),
            AudioContentPart(mime_type="audio/wav", data=b"audio"),
            VideoContentPart(mime_type="video/mp4", data=b"video"),
            TextContentPart(text="after media"),
          )
        ),
        AssistantMessage(
          content=assistant,
          tool_calls=(
            ToolCall(id="c1", tool="inspect", arguments={"query": arguments}),
            ToolCall(id="c2", tool="inspect", arguments={}),
          ),
        ),
        ToolResultMessage(
          results=(
            ToolResult(tool_call_id="c1", content=string_result),
            ToolResult(tool_call_id="c2", content=json_result, is_error=True),
          )
        ),
      )
    ),
  )
  expected = (
    f"[branch_summary from other]: {earlier_branch}\n"
    f"[user]: {user} [image: image/png] [audio: audio/wav] [video: video/mp4] after media\n"
    f"[assistant]: {assistant} | tool_calls="
    f'[inspect({{"query": "{arguments}"}}), inspect({{}})]\n'
    f"[tool_result]: c1 (error=False): {string_result} ; c2 (error=True): "
    + json.dumps(json_result, ensure_ascii=False)
  )
  chunks: list[str] = []
  label = "Messages to compact" if kind == "compaction" else "Branch messages"

  async def chat(cls, model, messages, tools, tool_choice):
    assert tools == () and tool_choice is None
    prompt = messages[1].content[0].text
    prefix, chunk = prompt.split(f"\n\n{label}:\n", 1)
    assert "Additional instructions: Preserve probe" in prefix
    if chunks:
      assert f"Previous summary:\nfold-{len(chunks)}" in prefix
    elif kind == "compaction":
      assert "Previous summary:\nprior compaction" in prefix
    if context_window_tokens is not None:
      assert estimate_messages_tokens(messages) <= context_window_tokens - 256
    assert chunk
    chunks.append(chunk)
    return AssistantMessage(content=f"fold-{len(chunks)}")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    if kind == "compaction":
      summary = await summarize_for_compaction(
        1,
        CompactionPlan("prior compaction", entries, None, 0, {}),
        context_window_tokens=context_window_tokens,
        custom_instructions="Preserve probe",
      )
    else:
      summary = await summarize_branch(
        1,
        entries,
        context_window_tokens=context_window_tokens,
        custom_instructions="Preserve probe",
      )
    assert "".join(chunks) == expected
    assert (len(chunks) == 1) == (context_window_tokens is None)
    assert summary == f"fold-{len(chunks)}"

  async_runner.run(scenario())


def test_empty_later_summary_aborts_compaction_without_persisting(
  monkeypatch, async_runner
):
  backend = InMemoryThreadPersistenceBackend()
  chunks = 0

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal chunks
    chunks += 1
    return AssistantMessage(content="first fold" if chunks == 1 else " ")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread((), backend=backend, context_window_tokens=1_024)
    snapshot = await backend.append(
      thread.id,
      (
        _user("oversized " * 2_000),
        AssistantMessage(content="old reply"),
        _user("recent " * 300),
      ),
    )
    await thread.refresh()
    assert await thread.compact() is None
    assert chunks == 2
    assert await backend.read(thread.id) == snapshot
    assert thread.entries == snapshot.entries

  async_runner.run(scenario())


def test_branch_summary_failure_preserves_leaf_and_allows_retry(monkeypatch, async_runner):
  backend = InMemoryThreadPersistenceBackend()
  should_fail = True

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal should_fail
    if should_fail:
      should_fail = False
      raise RuntimeError("summary model unavailable")
    return AssistantMessage(content="Recovered abandoned branch summary.")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread((), backend=backend)
    await backend.append(
      thread.id,
      (_user("root"), AssistantMessage(content="a1"), _user("abandoned")),
    )
    await thread.refresh()
    root_user_id = thread.entries[1].id
    original_leaf = thread.leaf_id

    with pytest.raises(RuntimeError, match="summary model unavailable"):
      await thread.branch(root_user_id, summarize_abandoned=True)

    assert thread.leaf_id == original_leaf
    assert (await backend.read(thread.id)).leaf_id == original_leaf

    new_leaf = await thread.branch(root_user_id, summarize_abandoned=True)
    assert new_leaf != root_user_id
    assert any(
      isinstance(entry, BranchSummaryEntry)
      and entry.summary == "Recovered abandoned branch summary."
      for entry in thread.get_branch()
    )

  async_runner.run(scenario())


def test_json_line_count_and_validation_error_omits_input(monkeypatch, async_runner):
  from inkcre_core.business.agent.truncation import (
    serialize_tool_content,
    truncate_tool_result,
  )

  serialized, total_lines, is_json = serialize_tool_content(["a\nb", "c\nd"])
  assert is_json and total_lines == 6
  truncated_result, record = truncate_tool_result(
    "list_tool",
    ToolResult(tool_call_id="c1", content=["a\nb", "c\nd"]),
    lambda: "out_1",
    ToolOutputTruncationConfig(max_chars=1_000, max_lines=4),
  )
  assert record is not None and record.total_lines == 6
  assert isinstance(truncated_result.content, dict)
  assert truncated_result.content["truncated"] is True

  class _StrictInput(pydantic.BaseModel):
    a: str
    b: str

  async def handler(input: pydantic.BaseModel) -> bool:
    assert isinstance(input, _StrictInput)
    return bool(input.a + input.b)

  tool = BoundAgentTool(
    definition=FunctionTool(
      id="strict", description="strict", input_schema=_StrictInput.model_json_schema()
    ),
    input_model=_StrictInput,
    handler=handler,
  )

  step = 0
  seen_error: list[ToolResult] = []

  async def chat(cls, model, messages, tools, tool_choice):
    nonlocal step
    step += 1
    if step == 1:
      return AssistantMessage(
        tool_calls=(ToolCall(id="bad", tool="strict", arguments={"extra": "X" * 3_000}),)
      )
    assert isinstance(messages[-1], ToolResultMessage)
    seen_error.extend(messages[-1].results)
    return AssistantMessage(content="done")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  async def scenario():
    thread = await _make_thread((tool,))
    assert await thread.start_turn(_user("go")) == TurnTermination.COMPLETED
    assert len(seen_error) == 1 and seen_error[0].is_error
    rendered = json.dumps(seen_error[0].content)
    assert "X" * 100 not in rendered

  async_runner.run(scenario())
