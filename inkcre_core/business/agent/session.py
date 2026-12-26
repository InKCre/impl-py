from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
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
  while True:
    candidate = uuid.uuid4().hex[:8]
    if candidate not in existing:
      return candidate


def entries_from_messages(
  messages: Sequence[Message],
  *,
  start_parent_id: str | None = None,
  existing: Iterable[str] = (),
) -> tuple[MessageEntry, ...]:
  parent_id = start_parent_id
  entries: list[MessageEntry] = []
  used = set(existing)
  for message in messages:
    entry_id = new_entry_id(used)
    used.add(entry_id)
    entries.append(MessageEntry(id=entry_id, parent_id=parent_id, message=message))
    parent_id = entry_id
  return tuple(entries)


def get_branch(
  entries: Sequence[SessionEntry], leaf_id: str | None, *, validate_all: bool = False
) -> tuple[SessionEntry, ...]:
  """Read one path. At snapshot admission also check every off-path parent chain."""
  by_id: dict[str, SessionEntry] = {}
  for entry in entries:
    if entry.id in by_id:
      raise ValueError(f"Duplicate session entry ID: {entry.id!r}")
    by_id[entry.id] = entry
  if not entries:
    if leaf_id is not None:
      raise ValueError(f"Session leaf_id {leaf_id!r} does not exist in empty tree")
    return ()
  if leaf_id is None:
    leaf_id = entries[-1].id
  if leaf_id not in by_id:
    raise ValueError(f"Session leaf_id {leaf_id!r} does not exist")

  checked: set[str] = set()

  def ancestors(key: str) -> dict[str, SessionEntry]:
    path: dict[str, SessionEntry] = {}
    while key not in checked:
      if key in path:
        raise ValueError(f"Cycle detected in session tree at {key!r}")
      entry = by_id[key]
      path[key] = entry
      if entry.parent_id is None:
        break
      key = entry.parent_id
      if key not in by_id:
        raise ValueError(f"Session entry {entry.id!r} references missing parent {key!r}")
    return path

  branch = ancestors(leaf_id)
  if validate_all:
    checked.update(branch)
    for key in by_id:
      if key not in checked:
        checked.update(ancestors(key))
  return tuple(reversed(branch.values()))


def validate_session_tree(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> str | None:
  branch = get_branch(entries, leaf_id, validate_all=True)
  return branch[-1].id if branch else None


def messages_from_branch(branch: Sequence[SessionEntry]) -> tuple[Message, ...]:
  return tuple(entry.message for entry in branch if isinstance(entry, MessageEntry))


def branch_messages(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> tuple[Message, ...]:
  return messages_from_branch(get_branch(entries, leaf_id))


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


def retained_history(
  branch: tuple[SessionEntry, ...],
  *,
  can_start: Callable[[SessionEntry], bool] = lambda _: True,
) -> tuple[CompactionEntry | None, tuple[SessionEntry, ...]]:
  """The latest summary replaces the prefix before its first retained entry."""
  latest = next((e for e in reversed(branch) if isinstance(e, CompactionEntry)), None)
  if latest is None:
    return None, branch
  # Replay accepts any saved marker. A new summary can only resume at an
  # entry it can summarize. Missing markers fall back to the latest summary.
  start = next(
    i
    for i, entry in enumerate(branch)
    if entry is latest or (entry.id == latest.first_kept_entry_id and can_start(entry))
  )
  return latest, branch[start:]


def build_llm_messages(
  entries: Sequence[SessionEntry], leaf_id: str | None
) -> tuple[Message, ...]:
  branch = get_branch(entries, leaf_id)
  system_entry_id: str | None = None
  result: list[Message] = []
  for entry in branch:
    if isinstance(entry, MessageEntry):
      if isinstance(entry.message, SystemMessage):
        system_entry_id = entry.id
        result.append(entry.message)
      break

  compaction, retained = retained_history(branch)
  if compaction is not None:
    result.append(_format_compaction_message(compaction))
  for entry in retained:
    if isinstance(entry, MessageEntry) and entry.id != system_entry_id:
      result.append(entry.message)
    elif isinstance(entry, BranchSummaryEntry):
      result.append(_format_branch_summary_message(entry))
  return validate_message_history(result)
