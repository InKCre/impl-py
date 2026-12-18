from __future__ import annotations

from collections.abc import Collection, Sequence
import typing
import uuid

import pydantic

from inkcre_core.schemas.ai import (
  JSONValue,
  Message,
  SystemMessage,
  TextContentPart,
  UserMessage,
  validate_message_history,
)


class MessageEntry(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["message"] = "message"
  id: str = pydantic.Field(min_length=1)
  parent_id: str | None = None
  message: Message


class CompactionEntry(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["compaction"] = "compaction"
  id: str = pydantic.Field(min_length=1)
  parent_id: str | None = None
  summary: str = pydantic.Field(min_length=1)
  first_kept_entry_id: str | None = None
  tokens_before: int = pydantic.Field(ge=0)
  compacted_count: int = pydantic.Field(ge=0)
  details: dict[str, JSONValue] = pydantic.Field(default_factory=dict)


class BranchSummaryEntry(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["branch_summary"] = "branch_summary"
  id: str = pydantic.Field(min_length=1)
  parent_id: str | None = None
  from_entry_id: str = pydantic.Field(min_length=1)
  summary: str = pydantic.Field(min_length=1)
  details: dict[str, JSONValue] = pydantic.Field(default_factory=dict)


class CustomEntry(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["custom"] = "custom"
  id: str = pydantic.Field(min_length=1)
  parent_id: str | None = None
  custom_type: str = pydantic.Field(min_length=1)
  data: JSONValue = None


SessionEntry: typing.TypeAlias = typing.Annotated[
  MessageEntry | CompactionEntry | BranchSummaryEntry | CustomEntry,
  pydantic.Field(discriminator="type"),
]


def new_entry_id(existing: Collection[str] = ()) -> str:
  seen = set(existing)
  while True:
    candidate = uuid.uuid4().hex[:8]
    if candidate not in seen:
      return candidate


def entries_from_messages(
  messages: Sequence[Message], *, start_parent_id: str | None = None
) -> tuple[MessageEntry, ...]:
  parent_id = start_parent_id
  entries: list[MessageEntry] = []
  used: set[str] = set()
  for message in messages:
    entry_id = new_entry_id(used)
    used.add(entry_id)
    entries.append(MessageEntry(id=entry_id, parent_id=parent_id, message=message))
    parent_id = entry_id
  return tuple(entries)


def validate_session_tree(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> str | None:
  if not entries:
    if leaf_id is not None:
      raise ValueError(f"Session leaf_id {leaf_id!r} does not exist in empty tree")
    return None

  by_id: dict[str, SessionEntry] = {}
  for entry in entries:
    if entry.id in by_id:
      raise ValueError(f"Duplicate session entry ID: {entry.id!r}")
    by_id[entry.id] = entry

  for entry in entries:
    if entry.parent_id is not None and entry.parent_id not in by_id:
      raise ValueError(
        f"Session entry {entry.id!r} references missing parent {entry.parent_id!r}"
      )

  state: dict[str, int] = {}
  for entry in entries:
    if state.get(entry.id, 0) == 2:
      continue
    trail: list[str] = []
    cursor: SessionEntry | None = entry
    while cursor is not None:
      status = state.get(cursor.id, 0)
      if status == 1:
        raise ValueError(f"Cycle detected in session tree at {cursor.id!r}")
      if status == 2:
        break
      state[cursor.id] = 1
      trail.append(cursor.id)
      cursor = by_id[cursor.parent_id] if cursor.parent_id is not None else None
    for visited_id in trail:
      state[visited_id] = 2

  resolved_leaf = entries[-1].id if leaf_id is None else leaf_id
  if resolved_leaf not in by_id:
    raise ValueError(f"Session leaf_id {resolved_leaf!r} does not exist")
  return resolved_leaf


def get_branch(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> tuple[SessionEntry, ...]:
  if not entries:
    if leaf_id is not None:
      raise ValueError(f"Session leaf_id {leaf_id!r} does not exist in empty tree")
    return ()
  by_id: dict[str, SessionEntry] = {}
  for entry in entries:
    if entry.id in by_id:
      raise ValueError(f"Duplicate session entry ID: {entry.id!r}")
    by_id[entry.id] = entry
  resolved_leaf = entries[-1].id if leaf_id is None else leaf_id
  if resolved_leaf not in by_id:
    raise ValueError(f"Session leaf_id {resolved_leaf!r} does not exist")
  chain: list[SessionEntry] = []
  visited: set[str] = set()
  cursor: SessionEntry | None = by_id[resolved_leaf]
  while cursor is not None:
    if cursor.id in visited:
      raise ValueError(f"Cycle detected in session tree at {cursor.id!r}")
    visited.add(cursor.id)
    chain.append(cursor)
    if cursor.parent_id is None:
      cursor = None
    elif cursor.parent_id not in by_id:
      raise ValueError(
        f"Session entry {cursor.id!r} references missing parent {cursor.parent_id!r}"
      )
    else:
      cursor = by_id[cursor.parent_id]
  chain.reverse()
  return tuple(chain)


def branch_messages(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> tuple[Message, ...]:
  return tuple(
    entry.message
    for entry in get_branch(entries, leaf_id)
    if isinstance(entry, MessageEntry)
  )


def _format_compaction_message(entry: CompactionEntry) -> UserMessage:
  lines = ["[Context Compaction Summary]", entry.summary.strip()]
  output_ids = entry.details.get("output_ids")
  if isinstance(output_ids, list) and output_ids:
    joined = ", ".join(str(item) for item in output_ids)
    lines.append(f"Retained truncated tool output IDs: {joined}")
  return UserMessage(content=(TextContentPart(text="\n\n".join(lines)),))


def _format_branch_summary_message(entry: BranchSummaryEntry) -> UserMessage:
  text = f"[Branch Summary from {entry.from_entry_id}]\n\n{entry.summary.strip()}"
  return UserMessage(content=(TextContentPart(text=text),))


def build_llm_messages(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> tuple[Message, ...]:
  branch = get_branch(entries, leaf_id)
  if not branch:
    return ()

  system_entry_id: str | None = None
  result: list[Message] = []
  for entry in branch:
    if isinstance(entry, MessageEntry):
      if isinstance(entry.message, SystemMessage):
        system_entry_id = entry.id
        result.append(entry.message)
      break

  last_compaction_index: int | None = None
  for index, entry in enumerate(branch):
    if isinstance(entry, CompactionEntry):
      last_compaction_index = index

  if last_compaction_index is None:
    for entry in branch:
      if entry.id == system_entry_id:
        continue
      if isinstance(entry, MessageEntry):
        result.append(entry.message)
      elif isinstance(entry, BranchSummaryEntry):
        result.append(_format_branch_summary_message(entry))
    return validate_message_history(result)

  compaction = typing.cast(CompactionEntry, branch[last_compaction_index])
  result.append(_format_compaction_message(compaction))

  if compaction.first_kept_entry_id is not None:
    kept_start: int | None = None
    for index in range(last_compaction_index):
      if branch[index].id == compaction.first_kept_entry_id:
        kept_start = index
        break
    if kept_start is not None:
      for entry in branch[kept_start:last_compaction_index]:
        if entry.id == system_entry_id:
          continue
        if isinstance(entry, MessageEntry):
          result.append(entry.message)
        elif isinstance(entry, BranchSummaryEntry):
          result.append(_format_branch_summary_message(entry))

  for entry in branch[last_compaction_index + 1 :]:
    if entry.id == system_entry_id:
      continue
    if isinstance(entry, MessageEntry):
      result.append(entry.message)
    elif isinstance(entry, BranchSummaryEntry):
      result.append(_format_branch_summary_message(entry))

  return validate_message_history(result)
