from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
import json
import math
import typing

import pydantic

from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AIModelID,
  AssistantMessage,
  JSONValue,
  Message,
  SystemMessage,
  TextContentPart,
  ToolResultMessage,
  UserMessage,
)

from .session import (
  BranchSummaryEntry,
  CompactionEntry,
  MessageEntry,
  SessionEntry,
  get_branch,
)


class CompactionConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  enabled: bool = True
  reserve_tokens: int = pydantic.Field(default=16_384, ge=256)
  keep_recent_tokens: int = pydantic.Field(default=20_000, ge=256)
  min_messages_to_compact: int = pydantic.Field(default=4, ge=2)


def _effective_reserve(context_window_tokens: int, reserve_tokens: int) -> int:
  return min(reserve_tokens, max(256, context_window_tokens // 4))


def effective_compaction_budgets(
  context_window_tokens: int, config: CompactionConfig
) -> tuple[int, int, int]:
  reserve = _effective_reserve(context_window_tokens, config.reserve_tokens)
  threshold = context_window_tokens - reserve
  keep = min(config.keep_recent_tokens, max(0, threshold // 2))
  return threshold, reserve, keep


@dataclass(frozen=True, slots=True)
class CompactionPlan:
  previous_summary: str | None
  entries_to_summarize: tuple[MessageEntry | BranchSummaryEntry, ...]
  first_kept_entry_id: str | None
  tokens_before: int
  details: dict[str, JSONValue]


def estimate_text_tokens(text: str) -> int:
  if not text:
    return 0
  ascii_chars = sum(1 for ch in text if ord(ch) < 128)
  non_ascii = len(text) - ascii_chars
  return max(1, math.ceil(ascii_chars / 4 + non_ascii / 1.5))


def estimate_message_tokens(message: Message) -> int:
  if isinstance(message, SystemMessage):
    return 4 + estimate_text_tokens(message.content)
  if isinstance(message, UserMessage):
    tokens = 4
    for part in message.content:
      if part.type == "text":
        tokens += estimate_text_tokens(part.text)
      elif part.type == "image":
        tokens += 1_000
      elif part.type == "audio":
        tokens += 1_500
      else:
        tokens += 3_000
    return tokens
  if isinstance(message, AssistantMessage):
    tokens = 4 + estimate_text_tokens(message.content or "")
    for call in message.tool_calls:
      tokens += 8 + estimate_text_tokens(call.tool)
      tokens += estimate_text_tokens(json.dumps(call.arguments, ensure_ascii=False))
    return tokens
  tokens = 4
  for result in message.results:
    rendered = (
      result.content
      if isinstance(result.content, str)
      else json.dumps(result.content, ensure_ascii=False)
    )
    tokens += 6 + estimate_text_tokens(rendered)
  return tokens


def estimate_messages_tokens(messages: Sequence[Message]) -> int:
  return sum(estimate_message_tokens(message) for message in messages)


def extract_compaction_details(
  entries: Sequence[MessageEntry | BranchSummaryEntry],
  previous_details: dict[str, JSONValue] | None = None,
) -> dict[str, JSONValue]:
  tools_used: list[str] = []
  seen_tools: set[str] = set()
  output_ids: list[str] = []
  seen_outputs: set[str] = set()
  previous_count = 0

  if previous_details:
    prev_tools = previous_details.get("tools_used")
    if isinstance(prev_tools, list):
      for item in prev_tools:
        if isinstance(item, str) and item not in seen_tools:
          seen_tools.add(item)
          tools_used.append(item)
    prev_outputs = previous_details.get("output_ids")
    if isinstance(prev_outputs, list):
      for item in prev_outputs:
        if isinstance(item, str) and item not in seen_outputs:
          seen_outputs.add(item)
          output_ids.append(item)
    prev_total = previous_details.get("compacted_messages")
    if isinstance(prev_total, int):
      previous_count = prev_total

  for entry in entries:
    if not isinstance(entry, MessageEntry):
      continue
    msg = entry.message
    if isinstance(msg, AssistantMessage):
      for call in msg.tool_calls:
        if call.tool not in seen_tools:
          seen_tools.add(call.tool)
          tools_used.append(call.tool)
    elif isinstance(msg, ToolResultMessage):
      for result in msg.results:
        if isinstance(result.content, dict) and result.content.get("truncated") is True:
          oid = result.content.get("output_id")
          if isinstance(oid, str) and oid not in seen_outputs:
            seen_outputs.add(oid)
            output_ids.append(oid)

  return {
    "tools_used": typing.cast(JSONValue, tools_used),
    "output_ids": typing.cast(JSONValue, output_ids),
    "compacted_messages": previous_count + len(entries),
  }


def select_compaction_cut(
  entries: Sequence[SessionEntry],
  leaf_id: str | None,
  *,
  keep_recent_tokens: int,
  min_messages_to_compact: int,
  tokens_before: int | None = None,
) -> CompactionPlan | None:
  branch = get_branch(entries, leaf_id)
  if not branch:
    return None

  last_compaction: CompactionEntry | None = None
  last_compaction_idx = -1
  for index, entry in enumerate(branch):
    if isinstance(entry, CompactionEntry):
      last_compaction = entry
      last_compaction_idx = index

  active_entries: list[MessageEntry | BranchSummaryEntry] = []
  if last_compaction is not None:
    if last_compaction.first_kept_entry_id is not None:
      for entry in branch[:last_compaction_idx]:
        if isinstance(entry, (MessageEntry, BranchSummaryEntry)) and (
          entry.id == last_compaction.first_kept_entry_id or active_entries
        ):
          if not (
            isinstance(entry, MessageEntry) and isinstance(entry.message, SystemMessage)
          ):
            active_entries.append(entry)
    for entry in branch[last_compaction_idx + 1 :]:
      if isinstance(entry, (MessageEntry, BranchSummaryEntry)) and not (
        isinstance(entry, MessageEntry) and isinstance(entry.message, SystemMessage)
      ):
        active_entries.append(entry)
  else:
    for entry in branch:
      if isinstance(entry, (MessageEntry, BranchSummaryEntry)) and not (
        isinstance(entry, MessageEntry) and isinstance(entry.message, SystemMessage)
      ):
        active_entries.append(entry)

  if len(active_entries) < min_messages_to_compact:
    return None

  kept_tokens = 0
  cut_index = len(active_entries)
  for idx in range(len(active_entries) - 1, -1, -1):
    entry = active_entries[idx]
    if isinstance(entry, MessageEntry):
      kept_tokens += estimate_message_tokens(entry.message)
    else:
      kept_tokens += 4 + estimate_text_tokens(entry.summary)
    if kept_tokens >= keep_recent_tokens:
      cut_index = idx
      break
  else:
    cut_index = 0

  # Never start the kept tail with a ToolResultMessage (would orphan its AssistantMessage).
  while (
    cut_index > 0
    and isinstance(active_entries[cut_index], MessageEntry)
    and isinstance(
      typing.cast(MessageEntry, active_entries[cut_index]).message, ToolResultMessage
    )
  ):
    cut_index -= 1

  if cut_index < min_messages_to_compact:
    return None

  to_summarize = tuple(active_entries[:cut_index])
  first_kept = active_entries[cut_index].id if cut_index < len(active_entries) else None
  computed_tokens = (
    tokens_before
    if tokens_before is not None
    else estimate_messages_tokens(
      [entry.message for entry in active_entries if isinstance(entry, MessageEntry)]
    )
  )
  details = extract_compaction_details(
    to_summarize,
    previous_details=last_compaction.details if last_compaction else None,
  )
  return CompactionPlan(
    previous_summary=last_compaction.summary if last_compaction else None,
    entries_to_summarize=to_summarize,
    first_kept_entry_id=first_kept,
    tokens_before=computed_tokens,
    details=details,
  )


def _render_entries_for_summary(
  entries: Sequence[MessageEntry | BranchSummaryEntry],
) -> Iterator[str]:
  for entry in entries:
    if isinstance(entry, BranchSummaryEntry):
      yield f"[branch_summary from {entry.from_entry_id}]: {entry.summary}"
      continue
    msg = entry.message
    if isinstance(msg, UserMessage):
      parts = [
        part.text if part.type == "text" else f"[{part.type}: {part.mime_type}]"
        for part in msg.content
      ]
      yield f"[user]: {' '.join(parts)}"
    elif isinstance(msg, AssistantMessage):
      chunks = []
      if msg.content:
        chunks.append(msg.content)
      if msg.tool_calls:
        calls = ", ".join(
          f"{call.tool}({json.dumps(call.arguments, ensure_ascii=False)})"
          for call in msg.tool_calls
        )
        chunks.append(f"tool_calls=[{calls}]")
      yield f"[assistant]: {' | '.join(chunks)}"
    elif isinstance(msg, ToolResultMessage):
      rendered = []
      for res in msg.results:
        body = (
          res.content
          if isinstance(res.content, str)
          else json.dumps(res.content, ensure_ascii=False)
        )
        rendered.append(f"{res.tool_call_id} (error={res.is_error}): {body}")
      yield f"[tool_result]: {' ; '.join(rendered)}"


def _take_summary_chunk(
  blocks: deque[str], offset: int, token_budget: int
) -> tuple[str, int]:
  # Use the same character weights as estimate_text_tokens, in twelfths of a token.
  remaining = token_budget * 12
  pieces: list[str] = []
  while blocks:
    block = blocks[0]
    end = offset
    while end < len(block):
      cost = 3 if block[end].isascii() else 8
      if cost > remaining:
        break
      remaining -= cost
      end += 1

    if end < len(block):
      if not pieces:
        pieces.append(block[offset:end])
        offset = end
      break
    pieces.append(block[offset:])
    blocks.popleft()
    offset = 0
  return "".join(pieces), offset


async def _fold_summary(  # noqa: PLR0913
  model: AIModelID,
  entries: Sequence[MessageEntry | BranchSummaryEntry],
  *,
  system_prompt: str,
  instructions: str,
  transcript_label: str,
  context_window_tokens: int | None,
  reserve_tokens: int,
  custom_instructions: str | None,
  running_summary: str | None = None,
) -> str | None:
  blocks = deque(
    block if index == 0 else "\n" + block
    for index, block in enumerate(_render_entries_for_summary(entries))
  )

  input_budget = 96_000
  if context_window_tokens is not None:
    reserve = _effective_reserve(context_window_tokens, reserve_tokens)
    input_budget = context_window_tokens - reserve
    instructions += f" Keep the summary within {reserve} tokens."
  if custom_instructions:
    instructions += f"\n\nAdditional instructions: {custom_instructions}"

  # Account for two message envelopes and fixed prompt text on every request.
  prompt_overhead = 8 + estimate_text_tokens(system_prompt)
  offset = 0
  while blocks:
    prefix = instructions
    if running_summary:
      prefix += f"\n\nPrevious summary:\n{running_summary}"
    prefix += f"\n\n{transcript_label}:\n"
    transcript_budget = input_budget - prompt_overhead - estimate_text_tokens(prefix)
    if transcript_budget <= 0:
      return None
    chunk, offset = _take_summary_chunk(blocks, offset, transcript_budget)
    response = await AIManager.chat(
      model,
      (
        SystemMessage(content=system_prompt),
        UserMessage(content=(TextContentPart(text=prefix + chunk),)),
      ),
      (),
      None,
    )
    running_summary = (response.content or "").strip()
    if not running_summary:
      return None

  return running_summary


async def summarize_for_compaction(
  model: AIModelID,
  plan: CompactionPlan,
  *,
  custom_instructions: str | None = None,
  context_window_tokens: int | None = None,
  reserve_tokens: int = 16_384,
) -> str | None:
  return await _fold_summary(
    model,
    plan.entries_to_summarize,
    system_prompt=(
      "You are a precise context compaction assistant. Output plain summary text."
    ),
    instructions=(
      "Update the conversation summary from the history below and any previous summary. "
      "Preserve: (1) user goal and constraints, (2) key verified facts, entity/block IDs, "
      "and retained tool output IDs, (3) completed actions, and (4) remaining open work."
    ),
    transcript_label="Messages to compact",
    context_window_tokens=context_window_tokens,
    reserve_tokens=reserve_tokens,
    custom_instructions=custom_instructions,
    running_summary=plan.previous_summary,
  )


async def summarize_branch(
  model: AIModelID,
  entries: Sequence[SessionEntry],
  *,
  custom_instructions: str | None = None,
  context_window_tokens: int | None = None,
  reserve_tokens: int = 16_384,
) -> str:
  message_entries = tuple(
    entry
    for entry in entries
    if isinstance(entry, BranchSummaryEntry)
    or (isinstance(entry, MessageEntry) and not isinstance(entry.message, SystemMessage))
  )
  if not message_entries:
    return "Empty branch."

  summary = await _fold_summary(
    model,
    message_entries,
    system_prompt=(
      "You are a precise branch summarization assistant. Output plain summary text."
    ),
    instructions=(
      "Update the summary of what was explored and concluded in this abandoned branch "
      "using the history below and any previous summary, so another branch can "
      "reference it without repeating work."
    ),
    transcript_label="Branch messages",
    context_window_tokens=context_window_tokens,
    reserve_tokens=reserve_tokens,
    custom_instructions=custom_instructions,
  )
  return summary or f"Abandoned branch with {len(message_entries)} messages."
