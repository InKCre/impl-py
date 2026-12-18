from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import typing

import pydantic

from inkcre_core.schemas.ai import JSONValue, ToolResult

from .contracts import BoundAgentTool, ToolExecutionError


READ_TOOL_OUTPUT_TOOL = "read_tool_output"


class ToolOutputTruncationConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  enabled: bool = True
  max_chars: int = pydantic.Field(default=8_000, ge=100, le=200_000)
  max_lines: int = pydantic.Field(default=200, ge=1, le=20_000)
  max_page_chars: int = pydantic.Field(default=16_000, ge=100, le=200_000)
  expose_reader: typing.Literal["on_truncation", "always", "never"] = "on_truncation"


class ReadToolOutputInput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  output_id: str = pydantic.Field(min_length=1)
  offset: int = pydantic.Field(default=0, ge=0)
  limit: int = pydantic.Field(default=8_000, ge=1, le=16_000)


class StoredToolOutput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  output_id: str
  tool: str
  tool_call_id: str
  serialized: str
  total_chars: int
  total_lines: int
  is_json: bool


def _is_escaped_json_newline(text: str, pos: int) -> bool:
  if pos < 0 or pos + 1 >= len(text) or text[pos : pos + 2] != "\\n":
    return False
  backslashes = 0
  cursor = pos - 1
  while cursor >= 0 and text[cursor] == "\\":
    backslashes += 1
    cursor -= 1
  return backslashes % 2 == 0


def _line_break_ends(text: str, *, is_json: bool) -> list[int]:
  ends: list[int] = []
  idx = 0
  length = len(text)
  while idx < length:
    ch = text[idx]
    if ch == "\n":
      ends.append(idx + 1)
      idx += 1
    elif is_json and ch == "\\" and _is_escaped_json_newline(text, idx):
      ends.append(idx + 2)
      idx += 2
    else:
      idx += 1
  return ends


def _embedded_text_lines(value: JSONValue) -> int:
  if isinstance(value, str):
    return value.count("\n") + 1
  if isinstance(value, list):
    return sum(_embedded_text_lines(item) for item in value)
  if isinstance(value, dict):
    return sum(_embedded_text_lines(item) for item in value.values())
  return 0


def serialize_tool_content(content: JSONValue) -> tuple[str, int, bool]:
  if isinstance(content, str):
    return content, content.count("\n") + 1, False
  serialized = json.dumps(content, ensure_ascii=False, indent=2)
  total_lines = max(serialized.count("\n") + 1, _embedded_text_lines(content))
  return serialized, total_lines, True


def _avoid_trailing_backslash(text: str, start: int, end: int) -> int:
  backslashes = 0
  cursor = end - 1
  while cursor >= start and text[cursor] == "\\":
    backslashes += 1
    cursor -= 1
  if backslashes % 2 == 1 and end - 1 > start:
    return end - 1
  return end


def _snap_head_end(text: str, offset: int, raw_end: int, *, is_json: bool) -> int:
  if raw_end >= len(text):
    return len(text)

  best = -1
  newline = text.rfind("\n", offset, raw_end)
  if newline > offset:
    best = newline + 1

  if is_json:
    search_end = raw_end
    while search_end > offset:
      escaped = text.rfind("\\n", offset, search_end)
      if escaped <= offset:
        break
      if _is_escaped_json_newline(text, escaped) and escaped + 2 <= raw_end:
        best = max(best, escaped + 2)
        break
      search_end = escaped

  if best > offset:
    return best
  snapped = _avoid_trailing_backslash(text, offset, raw_end) if is_json else raw_end
  return max(snapped, min(offset + 1, len(text)))


def _nth_line_end(text: str, max_lines: int, *, is_json: bool) -> int:
  breaks = _line_break_ends(text, is_json=is_json)
  if len(breaks) >= max_lines:
    return breaks[max_lines - 1]
  return len(text)


@dataclass(frozen=True, slots=True)
class TextPage:
  text: str
  offset: int
  next_offset: int
  total_chars: int
  has_more: bool


def truncate_text(
  text: str,
  *,
  max_chars: int,
  max_lines: int,
  is_json: bool,
) -> TextPage:
  total = len(text)
  line_end = _nth_line_end(text, max_lines, is_json=is_json)
  raw_end = min(total, max_chars, line_end)
  end = _snap_head_end(text, 0, raw_end, is_json=is_json)
  return TextPage(
    text=text[:end],
    offset=0,
    next_offset=end,
    total_chars=total,
    has_more=end < total,
  )


def slice_spilled_text(text: str, *, offset: int, limit: int, is_json: bool) -> TextPage:
  total = len(text)
  if offset >= total:
    return TextPage(
      text="", offset=offset, next_offset=total, total_chars=total, has_more=False
    )
  raw_end = min(total, offset + limit)
  end = _snap_head_end(text, offset, raw_end, is_json=is_json)
  return TextPage(
    text=text[offset:end],
    offset=offset,
    next_offset=end,
    total_chars=total,
    has_more=end < total,
  )


def truncate_tool_result(  # noqa: PLR0913
  tool_name: str,
  result: ToolResult,
  allocate_output_id: Callable[[], str],
  config: ToolOutputTruncationConfig,
  *,
  truncate_output: bool = True,
  reader_available: bool = True,
) -> tuple[ToolResult, StoredToolOutput | None]:
  if not config.enabled or not truncate_output:
    return result, None

  serialized, total_lines, is_json = serialize_tool_content(result.content)
  if len(serialized) <= config.max_chars and total_lines <= config.max_lines:
    return result, None

  record = StoredToolOutput(
    output_id=allocate_output_id(),
    tool=tool_name,
    tool_call_id=result.tool_call_id,
    serialized=serialized,
    total_chars=len(serialized),
    total_lines=total_lines,
    is_json=is_json,
  )
  page = truncate_text(
    serialized,
    max_chars=config.max_chars,
    max_lines=config.max_lines,
    is_json=is_json,
  )
  returned_chars = len(page.text)
  if not reader_available:
    notice = (
      f"Tool output truncated ({returned_chars}/{record.total_chars} chars, "
      f"{record.total_lines} lines; reader tool unavailable)."
    )
  else:
    notice = (
      f"Tool output truncated ({returned_chars}/{record.total_chars} chars, "
      f"{record.total_lines} lines). Call {READ_TOOL_OUTPUT_TOOL}"
      f'(output_id="{record.output_id}", offset={page.next_offset}) to read more.'
    )

  payload: dict[str, JSONValue] = {
    "truncated": True,
    "output_id": record.output_id,
    "tool": tool_name,
    "total_chars": record.total_chars,
    "total_lines": record.total_lines,
    "offset": page.offset,
    "returned_chars": returned_chars,
    "next_offset": page.next_offset,
    "has_more": page.has_more,
    "content": page.text,
    "notice": notice,
  }
  return ToolResult(
    tool_call_id=result.tool_call_id,
    content=payload,
    is_error=result.is_error,
  ), record


def read_output_page(
  outputs: tuple[StoredToolOutput, ...],
  input: ReadToolOutputInput,
  config: ToolOutputTruncationConfig,
) -> JSONValue:
  record = next((item for item in outputs if item.output_id == input.output_id), None)
  if record is None:
    raise ToolExecutionError(
      {
        "error": "unknown_output_id",
        "output_id": input.output_id,
        "available_output_ids": [item.output_id for item in outputs],
      }
    )
  page = slice_spilled_text(
    record.serialized,
    offset=input.offset,
    limit=min(input.limit, config.max_page_chars),
    is_json=record.is_json,
  )
  return {
    "output_id": record.output_id,
    "offset": page.offset,
    "next_offset": page.next_offset,
    "total_chars": record.total_chars,
    "total_lines": record.total_lines,
    "returned_chars": len(page.text),
    "has_more": page.has_more,
    "content": page.text,
  }


def build_read_tool_output_bound_tool(
  read_tool_output: Callable[[ReadToolOutputInput], JSONValue],
) -> BoundAgentTool:
  from inkcre_core.schemas.ai import FunctionTool

  definition = FunctionTool(
    id=READ_TOOL_OUTPUT_TOOL,
    description=(
      "Read a paginated character slice of a truncated tool output using its output_id "
      "and offset."
    ),
    input_schema=ReadToolOutputInput.model_json_schema(),
  )
  return BoundAgentTool(
    definition=definition,
    input_model=ReadToolOutputInput,
    handler=typing.cast(typing.Any, read_tool_output),
    truncate_output=False,
  )
