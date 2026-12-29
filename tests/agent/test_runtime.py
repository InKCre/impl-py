"""Task budgets, cancellation, complete tool results and saved histories."""

import asyncio
import json

import pydantic
import pytest

from inkcre_core.business.agent import (
  READ_TOOL_OUTPUT_TOOL,
  AgentRuntimeConfig,
  AgentTurnActiveError,
  BoundAgentTool,
  BranchSummaryEntry,
  CompactionEntry,
  CustomEntry,
  Thread,
  ThreadState,
  ToolExecutionError,
  ToolOutputTruncationConfig,
  TurnTermination,
)
from inkcre_core.business.agent.session import entries_from_messages
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AssistantMessage,
  NamedToolChoice,
  SystemMessage,
  ToolCall,
  ToolResultMessage,
  UserMessage,
)
from tests.agent.runtime import make_thread, script_model


class _TextInput(pydantic.BaseModel):
  value: str = ""


def _tool(
  name: str, handler, *, truncate_output: bool = True
) -> BoundAgentTool[_TextInput]:
  return BoundAgentTool.from_handler(
    name, _TextInput, handler, description=name, truncate_output=truncate_output
  )


_user = UserMessage.from_text


async def test_tool_output_truncation_and_lossless_pagination(monkeypatch):
  lines = [f"line-{i:04d} 片段🌿 " + "x" * 90 + r"\n" for i in range(250)]
  payload = {"results": [{"result": "\n".join(lines) + "\nTAIL-MARKER"}]}
  logs = [f"log-{i:03d}\n" for i in range(250)]
  calls = tuple(
    ToolCall(id=tool, tool=tool, arguments={})
    for tool in ("document", "status", "logs", "raw")
  )
  missing = ToolCall(
    id="bad", tool=READ_TOOL_OUTPUT_TOOL, arguments={"output_id": "missing"}
  )
  chat = script_model(
    monkeypatch,
    AssistantMessage(tool_calls=calls),
    AssistantMessage(tool_calls=(missing,)),
    AssistantMessage(content="done"),
  )
  thread = make_thread(
    (
      _tool("document", lambda _: payload),
      _tool("status", lambda _: {"ok": True}),
      _tool("logs", lambda _: "".join(logs)),
      _tool("raw", lambda _: "Z" * 10_000, truncate_output=False),
    ),
    runtime=AgentRuntimeConfig(truncation=ToolOutputTruncationConfig(max_chars=4_000)),
  )
  assert await thread.start_turn(_user("go")) == TurnTermination.COMPLETED

  initial, exposed, finished = chat.await_args_list
  assert READ_TOOL_OUTPUT_TOOL not in {tool.id for tool in initial.args[2]}
  assert READ_TOOL_OUTPUT_TOOL in {tool.id for tool in exposed.args[2]}
  document, short, head, raw = exposed.args[1][-1].results
  assert short.content == {"ok": True} and raw.content == "Z" * 10_000
  assert head.content == "".join(logs)
  (error,) = finished.args[1][-1].results
  assert error.is_error and error.content["error"] == "unknown_output_id"

  page = document.content
  assert page["truncated"] and page["has_more"] and "mode" not in page
  assert "line-0000" in page["content"] and "line-0030" in page["content"]
  assert "TAIL-MARKER" not in page["content"]
  rendered = ""
  while True:
    assert isinstance(page, dict) and isinstance(page["content"], str)
    assert page["offset"] == len(rendered)
    assert page["returned_chars"] == len(page["content"]) > 0
    rendered += page["content"]
    assert page["next_offset"] == len(rendered)
    assert page["has_more"] == (len(rendered) < page["total_chars"])
    if not page["has_more"]:
      break
    page = thread.read_tool_output(output_id=page["output_id"], offset=page["next_offset"])
  assert json.loads(rendered) == payload
  assert page["total_lines"] == 1 and "片段🌿" in rendered


async def test_saved_summary_replays_selected_context_on_next_turn(monkeypatch):
  system, hidden = entries_from_messages([SystemMessage(content="rule"), _user("old")])
  note = CustomEntry(id="note", parent_id=hidden.id, custom_type="annotation")
  branch = BranchSummaryEntry(
    id="branch", parent_id=note.id, from_entry_id="fork", summary="kept"
  )
  (user,) = entries_from_messages([_user("before")], start_parent_id=branch.id)
  summary = CompactionEntry(
    id="summary",
    parent_id=user.id,
    first_kept_entry_id=note.id,
    summary="prior",
    tokens_before=20,
    compacted_count=1,
  )
  (tail,) = entries_from_messages([_user("after")], start_parent_id=summary.id)
  state = ThreadState(
    model=1,
    tools=(),
    tool_choice=None,
    max_model_calls_per_turn=1,
    entries=(system, hidden, note, branch, user, summary, tail),
  )
  chat = script_model(monkeypatch, AssistantMessage(content="ok"))
  thread = Thread(ThreadState.model_validate_json(state.model_dump_json()), ())
  await thread.start_turn(_user("next"))
  (only_call,) = chat.await_args_list
  rule, prior, kept, *recent = only_call.args[1]
  assert rule == system.message and hidden.message in thread.messages
  assert isinstance(prior, UserMessage) and isinstance(kept, UserMessage)
  for message, expected in ((prior, "prior"), (kept, "kept")):
    assert any(part.type == "text" and expected in part.text for part in message.content)
  assert recent == [user.message, tail.message, _user("next")]


async def test_small_context_adds_no_calls_and_preserves_the_original_task(monkeypatch):
  calls = [
    AssistantMessage(tool_calls=(ToolCall(id=str(i), tool="echo", arguments={}),))
    for i in range(4)
  ]
  chat = script_model(monkeypatch, *calls, AssistantMessage(content="done"))
  payload = "长文🌿" * 1_500
  thread = make_thread(
    (_tool("echo", lambda _: payload),), budget=5, context_window_tokens=1_024
  )
  initial = _user("read all four")
  assert await thread.start_turn(initial) == TurnTermination.COMPLETED
  assert chat.await_count == 5
  history = chat.await_args_list[-1].args[1]
  assert history == thread.messages[:-1] and history[1] == initial
  assert [m.results[0].content for m in history if isinstance(m, ToolResultMessage)] == [
    payload
  ] * 4
  saved = ThreadState.model_validate_json(thread.snapshot.model_dump_json())
  assert saved.messages == thread.messages and not saved.entries


async def test_abort_preserves_only_committed_steps(monkeypatch):
  thread = make_thread(())
  answer = AssistantMessage(content="done")

  async def late_reply(*_):
    assert thread.abort()
    return answer

  monkeypatch.setattr(AIManager, "chat", late_reply)
  with pytest.raises(asyncio.CancelledError):
    await thread.start_turn(_user("cancel before commit"))
  assert [message.type for message in thread.messages] == ["system", "user"]

  def stop(message, executions):
    assert thread.abort()

  chat = script_model(monkeypatch, answer)
  with pytest.raises(asyncio.CancelledError):
    await thread.start_turn(_user("cancel after commit"), on_step_committed=stop)
  chat.assert_awaited_once()
  assert thread.messages[-1] == answer

  assert not thread.abort()


async def test_cancel_discards_unfinished_batch_including_spilled_output(monkeypatch):
  started = asyncio.Event()
  cancelled = asyncio.Event()

  async def slow(_):
    started.set()
    try:
      await asyncio.Event().wait()
    finally:
      cancelled.set()

  calls = tuple(ToolCall(id=name, tool=name, arguments={}) for name in ("spill", "slow"))
  script_model(monkeypatch, AssistantMessage(tool_calls=calls))
  thread = make_thread((_tool("spill", lambda _: "x" * 10_000), _tool("slow", slow)))
  task = thread.start_turn(_user("run"))
  await asyncio.wait_for(started.wait(), timeout=3)
  with pytest.raises(AgentTurnActiveError):
    thread.start_turn(_user("busy"))
  assert thread.tool_outputs == ()
  assert thread.abort()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert cancelled.is_set() and not thread.tool_outputs
  assert [message.type for message in thread.messages] == ["system", "user"]


async def test_restored_history_only_exposes_pages_from_selected_path(monkeypatch):
  # Two old branches reuse the same provider call ID, but only one is visible.
  tools = (_tool("emit", lambda input: input.value * 100),)
  forced = NamedToolChoice(tool="emit")
  call = ToolCall(id="same", tool="emit", arguments={"value": "visible"})
  reply = AssistantMessage(tool_calls=(call,))
  chat = script_model(monkeypatch, reply, reply, reply)
  thread = make_thread(
    tools,
    budget=1,
    tool_choice=forced,
    runtime=AgentRuntimeConfig(truncation=ToolOutputTruncationConfig(max_chars=100)),
  )
  await thread.start_turn(_user("abandoned"))
  await thread.start_turn(_user("chosen"))
  raw = json.loads(thread.snapshot.model_dump_json())
  raw["entries"] = [
    e.model_dump(mode="json") for e in entries_from_messages(thread.messages)
  ]
  entries = raw["entries"]
  chosen = next(
    e for e in entries if e["message"] == _user("chosen").model_dump(mode="json")
  )
  chosen["parent_id"] = entries[0]["id"]
  saved = ThreadState.model_validate(raw)
  with pytest.raises(ValueError, match="saved definitions"):
    Thread(saved, ())
  restored = Thread(saved, tools)
  assert _user("abandoned") not in restored.messages
  with pytest.raises(ToolExecutionError) as exc:
    restored.read_tool_output(output_id="out_1")
  assert exc.value.content == {
    "error": "unknown_output_id",
    "output_id": "out_1",
    "available_output_ids": ["out_2"],
  }
  page = restored.read_tool_output(output_id="out_2", limit=7)
  assert isinstance(page, dict) and page["content"] == "visible"
  await restored.start_turn(_user("continue"))
  initial, _, resumed = chat.await_args_list
  assert initial.args[3] == forced and resumed.args[3] == "auto"
  assert [t.id for t in resumed.args[2]] == ["emit", READ_TOOL_OUTPUT_TOOL]
  assert _user("abandoned") not in resumed.args[1]
  raw["tool_outputs"] *= 2
  with pytest.raises(pydantic.ValidationError, match="tool output IDs must be unique"):
    ThreadState.model_validate(raw)
