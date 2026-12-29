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
  CompactionConfig,
  CompactionEntry,
  CustomEntry,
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
  summarize_for_compaction,
)
from inkcre_core.business.agent.session import entries_from_messages
from inkcre_core.business.agent.truncation import truncate_tool_result
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AssistantMessage,
  AudioContentPart,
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
  lines = [f"line-{i:04d} " + "x" * 90 for i in range(250)]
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
    runtime=AgentRuntimeConfig(
      truncation=ToolOutputTruncationConfig(max_chars=4_000, max_lines=60)
    ),
  )
  assert await thread.start_turn(_user("go")) == TurnTermination.COMPLETED

  initial, exposed, finished = chat.await_args_list
  assert READ_TOOL_OUTPUT_TOOL not in {tool.id for tool in initial.args[2]}
  assert READ_TOOL_OUTPUT_TOOL in {tool.id for tool in exposed.args[2]}
  document, short, head, raw = exposed.args[1][-1].results
  assert short.content == {"ok": True} and raw.content == "Z" * 10_000
  assert head.content["content"] == "".join(logs[:60])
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
  prior, kept, *recent = build_llm_messages(entries, None)
  assert isinstance(prior, UserMessage) and isinstance(kept, UserMessage)
  for message, expected in ((prior, "prior"), (kept, "kept")):
    assert any(part.type == "text" and expected in part.text for part in message.content)
  assert recent == [user.message, tail.message]
  plan = select_compaction_cut(
    entries, None, keep_recent_tokens=1, min_messages_to_compact=2
  )
  if marker == "note":
    assert plan is None
  else:
    assert plan is not None and plan.entries_to_summarize == (branch, user)
    assert plan.first_kept_entry_id == tail.id


@pytest.mark.parametrize("context_window_tokens", [2_048, None])
async def test_auto_compaction_preserves_tool_pairs_and_history(
  monkeypatch, context_window_tokens
):
  assert estimate_text_tokens("你好世界hello") > 2
  calls = iter(
    [
      AssistantMessage(
        tool_calls=(ToolCall(id=f"call-{step}", tool="echo", arguments={"value": "abc"}),)
      )
      for step in range(1, 5)
    ]
    + [AssistantMessage(content="finished")]
  )
  summaries: list[str] = []

  async def chat(cls, model, messages, tools, tool_choice):
    if tools:
      return next(calls)
    assert tool_choice is None
    summaries.append(f"SUMMARY-{len(summaries)}: kept facts")
    return AssistantMessage(content=summaries[-1])

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  thread = make_thread(
    (_tool("echo", lambda input: {"echo": input.value * 750}),),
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
  initial = "start " * 90_000 if context_window_tokens is None else "start"
  outcome = await thread.start_turn(_user(initial))
  assert outcome == TurnTermination.COMPLETED
  assert thread.context_window_tokens == context_window_tokens
  saved = thread.snapshot
  compacted = [e for e in saved.entries if isinstance(e, CompactionEntry)]
  if context_window_tokens is None:
    assert not summaries and not compacted
  else:
    assert compacted[-1].summary == summaries[-1]
    assert compacted[-1].details["tools_used"] == ["echo"]
    llm_view = build_llm_messages(saved.entries, saved.leaf_id)
    assert isinstance(llm_view[0], SystemMessage)
    assert isinstance(llm_view[1], UserMessage)
    assert isinstance(llm_view[1].content[0], TextContentPart)
    assert "[Context Compaction Summary]" in llm_view[1].content[0].text
    assert not isinstance(llm_view[2], ToolResultMessage)

  assert any(
    isinstance(m, ToolResultMessage) and m.results[0].tool_call_id == "call-1"
    for m in thread.messages
  )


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


def test_json_line_limit_distinguishes_escaped_newlines_from_literal_text():
  result, record = truncate_tool_result(
    "list_tool",
    ToolResult(tool_call_id="c1", content=["literal \\n and a\nb", "c\nd"]),
    lambda: "out_1",
    ToolOutputTruncationConfig(max_lines=4),
  )
  assert record is not None and record.total_lines == 6
  assert isinstance(result.content, dict) and result.content["truncated"]
  assert str(result.content["content"]).endswith("c\\n")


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


@pytest.mark.parametrize("context_window_tokens", [1_024, 96_000])
async def test_summary_folds_full_transcript_in_order(monkeypatch, context_window_tokens):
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

  async def chat(cls, model, messages, tools, tool_choice):
    assert tools == () and tool_choice is None
    prompt = messages[1].content[0].text
    prefix, chunk = prompt.split("\n\nMessages to compact:\n", 1)
    if chunks:
      assert f"Previous summary:\nfold-{len(chunks)}" in prefix
    else:
      assert "Previous summary:\nprior compaction" in prefix
    assert estimate_messages_tokens(messages) <= context_window_tokens - 256
    assert chunk
    chunks.append(chunk)
    return AssistantMessage(content=f"fold-{len(chunks)}")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  summary = await summarize_for_compaction(
    1,
    CompactionPlan("prior compaction", entries, None, 0, {}),
    context_window_tokens=context_window_tokens,
    reserve_tokens=256,
  )
  assert "".join(chunks) == expected
  assert (len(chunks) == 1) == (context_window_tokens == 96_000)
  assert summary == f"fold-{len(chunks)}"


async def test_empty_summary_keeps_original_context(monkeypatch):
  old = _user("oversized " * 2_000)
  recent = _user("recent " * 300)
  reply = AssistantMessage(content="old reply")
  chat = script_model(
    monkeypatch,
    reply,
    AssistantMessage(content="partial"),
    AssistantMessage(content=" "),
    AssistantMessage(content="done"),
  )
  thread = make_thread(
    (),
    context_window_tokens=1_024,
    runtime=AgentRuntimeConfig(compaction=CompactionConfig(min_messages_to_compact=2)),
  )
  await thread.start_turn(old)
  await thread.start_turn(recent)
  assert chat.await_count == 4
  assert chat.await_args_list[-1].args[1][1:] == (old, reply, recent)
  assert all(e.type == "message" for e in thread.snapshot.entries)
