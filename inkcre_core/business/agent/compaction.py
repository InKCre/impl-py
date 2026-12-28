from __future__ import annotations

from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
import json
from typing import TypeGuard

import pydantic

from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import (
  AIModelID,
  AssistantMessage,
  JSONValue,
  Message,
  SystemMessage,
  ToolResultMessage,
  UserMessage,
)

from .contracts import check_cancelled
from .session import (
  BranchSummaryEntry,
  MessageEntry,
  SessionEntry,
  get_branch,
  retained_history,
)
from .truncation import truncated_output_id


class CompactionConfig(pydantic.BaseModel, extra="forbid", frozen=True):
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


_MEDIA_TOKENS = {"image": 1000, "audio": 1500, "video": 3000}


def _weight(text: str) -> int:
  """Twelfths of a token. Estimation and transcript cuts use the same weights."""
  ascii_count = len(text) if text.isascii() else len(text.encode("ascii", "ignore"))
  return 3 * ascii_count + 8 * (len(text) - ascii_count)


def estimate_text_tokens(text: str) -> int:
  return (_weight(text) + 11) // 12


def _body(content: JSONValue) -> str:
  return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def estimate_message_tokens(message: Message) -> int:
  if isinstance(message, SystemMessage):
    return 4 + estimate_text_tokens(message.content)
  if isinstance(message, UserMessage):
    return 4 + sum(
      estimate_text_tokens(part.text) if part.type == "text" else _MEDIA_TOKENS[part.type]
      for part in message.content
    )
  if isinstance(message, AssistantMessage):
    return (
      4
      + estimate_text_tokens(message.content or "")
      + sum(
        8 + estimate_text_tokens(call.tool) + estimate_text_tokens(_body(call.arguments))
        for call in message.tool_calls
      )
    )
  return 4 + sum(
    6 + estimate_text_tokens(_body(result.content)) for result in message.results
  )


def estimate_messages_tokens(messages: Sequence[Message]) -> int:
  return sum(estimate_message_tokens(message) for message in messages)


def extract_compaction_details(
  entries: Sequence[MessageEntry | BranchSummaryEntry],
  previous_details: dict[str, JSONValue] | None = None,
) -> dict[str, JSONValue]:
  previous = previous_details or {}

  def previous_ids(key: str) -> dict[str, None]:
    values = previous.get(key)
    if not isinstance(values, list):
      return {}
    return dict.fromkeys(item for item in values if isinstance(item, str))

  tools_used = previous_ids("tools_used")
  output_ids = previous_ids("output_ids")
  previous_count = previous.get("compacted_messages")
  if not isinstance(previous_count, int):
    previous_count = 0

  for entry in entries:
    match entry:
      case MessageEntry(message=AssistantMessage(tool_calls=calls)):
        for call in calls:
          tools_used[call.tool] = None
      case MessageEntry(message=ToolResultMessage(results=results)):
        for result in results:
          if (output_id := truncated_output_id(result)) is not None:
            output_ids[output_id] = None

  return {
    "tools_used": [*tools_used],
    "output_ids": [*output_ids],
    "compacted_messages": previous_count + len(entries),
  }


def _can_summarize(entry: SessionEntry) -> TypeGuard[MessageEntry | BranchSummaryEntry]:
  return isinstance(entry, BranchSummaryEntry) or (
    isinstance(entry, MessageEntry) and not isinstance(entry.message, SystemMessage)
  )


def select_compaction_cut(
  entries: Sequence[SessionEntry],
  leaf_id: str | None,
  *,
  keep_recent_tokens: int,
  min_messages_to_compact: int,
  tokens_before: int | None = None,
) -> CompactionPlan | None:
  last_compaction, retained = retained_history(
    get_branch(entries, leaf_id), can_start=_can_summarize
  )
  active_entries = tuple(e for e in retained if _can_summarize(e))

  kept_tokens = 0
  for cut_index in reversed(range(len(active_entries))):
    entry = active_entries[cut_index]
    if isinstance(entry, MessageEntry):
      kept_tokens += estimate_message_tokens(entry.message)
      # Tool results must stay with the assistant message that requested them.
      if isinstance(entry.message, ToolResultMessage):
        continue
    else:
      kept_tokens += 4 + estimate_text_tokens(entry.summary)
    if kept_tokens >= keep_recent_tokens:
      break
  else:
    cut_index = 0
  if cut_index < min_messages_to_compact:
    return None

  to_summarize = active_entries[:cut_index]
  first_kept = active_entries[cut_index].id if cut_index < len(active_entries) else None
  if tokens_before is None:
    tokens_before = estimate_messages_tokens(
      [entry.message for entry in active_entries if isinstance(entry, MessageEntry)]
    )
  return CompactionPlan(
    previous_summary=last_compaction.summary if last_compaction else None,
    entries_to_summarize=to_summarize,
    first_kept_entry_id=first_kept,
    tokens_before=tokens_before,
    details=extract_compaction_details(
      to_summarize, last_compaction.details if last_compaction else None
    ),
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
          f"{call.tool}({_body(call.arguments)})" for call in msg.tool_calls
        )
        chunks.append(f"tool_calls=[{calls}]")
      yield f"[assistant]: {' | '.join(chunks)}"
    elif isinstance(msg, ToolResultMessage):
      rendered = (
        f"{res.tool_call_id} (error={res.is_error}): {_body(res.content)}"
        for res in msg.results
      )
      yield f"[tool_result]: {' ; '.join(rendered)}"


def _take_summary_chunk(
  blocks: deque[str], offset: int, token_budget: int
) -> tuple[str, int]:
  remaining = token_budget * 12
  pieces: list[str] = []
  while blocks:
    block = blocks[0]
    # Prefer whole messages. Split only a message that cannot fit an empty chunk.
    limit = min(len(block), offset + remaining // 3)
    cost = _weight(block[offset:limit])
    if limit < len(block) or cost > remaining:
      if pieces:
        break
      end = bisect_right(
        range(1, limit + 1),
        remaining,
        lo=offset,
        key=lambda i: _weight(block[offset:i]),
      )
      return block[offset:end], end
    pieces.append(blocks.popleft()[offset:])
    remaining -= cost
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
  check_abort: Callable[[], None] = check_cancelled,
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
        UserMessage.from_text(prefix + chunk),
      ),
      (),
      None,
    )
    check_abort()
    running_summary = (response.content or "").strip()
    if not running_summary:
      return None

  return running_summary


async def summarize_for_compaction(  # noqa: PLR0913
  model: AIModelID,
  plan: CompactionPlan,
  *,
  custom_instructions: str | None = None,
  context_window_tokens: int | None = None,
  reserve_tokens: int = 16_384,
  check_abort: Callable[[], None] = check_cancelled,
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
    check_abort=check_abort,
  )


async def summarize_branch(
  model: AIModelID,
  entries: Sequence[SessionEntry],
  *,
  custom_instructions: str | None = None,
  context_window_tokens: int | None = None,
  reserve_tokens: int = 16_384,
) -> str:
  message_entries = tuple(e for e in entries if _can_summarize(e))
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
