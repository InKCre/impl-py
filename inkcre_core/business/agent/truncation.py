from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import re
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

  def _page_end(self, offset: int, limit: int, max_lines: int | None) -> int:
    text = self.serialized
    end = min(offset + limit, len(text))
    last_break = None
    for line, boundary in enumerate(_line_breaks(text, self.is_json, offset, end), 1):
      if line == max_lines:
        return boundary.end()
      if boundary.start() > offset:
        last_break = boundary.end()
    if end == len(text):
      return end
    if last_break is not None:
      return last_break
    # Even a single-character request must advance the cursor.
    if self.is_json and end > offset + 1 and _open_escape(text, end, offset):
      return end - 1
    return end

  def page(
    self, *, offset: int, limit: int, max_lines: int | None = None
  ) -> dict[str, JSONValue]:
    end = self._page_end(offset, limit, max_lines)
    content = self.serialized[offset:end]
    return {
      "output_id": self.output_id,
      "offset": offset,
      "next_offset": end,
      "total_chars": self.total_chars,
      "total_lines": self.total_lines,
      "returned_chars": len(content),
      "has_more": end < len(self.serialized),
      "content": content,
    }


def _open_escape(text: str, end: int, start: int = 0) -> bool:
  cursor = end
  while cursor > start and text[cursor - 1] == "\\":
    cursor -= 1
  return (end - cursor) % 2 == 1


_LINE_BREAK = re.compile(r"\n|\\n")


def _line_breaks(text: str, is_json: bool, start: int, end: int) -> Iterator[re.Match[str]]:
  # JSON strings encode a line break as \n, while \\n denotes literal text.
  for boundary in _LINE_BREAK.finditer(text, start, end):
    if boundary[0] == "\n" or (is_json and not _open_escape(text, boundary.start())):
      yield boundary


def serialize_tool_content(content: JSONValue) -> tuple[str, int, bool]:
  if isinstance(content, str):
    return content, content.count("\n") + 1, False
  serialized = json.dumps(content, ensure_ascii=False, indent=2)
  total_lines = sum(1 for _ in _line_breaks(serialized, True, 0, len(serialized))) + 1
  return serialized, total_lines, True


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
  page = record.page(offset=0, limit=config.max_chars, max_lines=config.max_lines)
  notice = (
    f"Tool output truncated ({page['returned_chars']}/{record.total_chars} chars, "
    f"{record.total_lines} lines"
  )
  if reader_available:
    notice += (
      f"). Call {READ_TOOL_OUTPUT_TOOL}"
      f'(output_id="{record.output_id}", offset={page["next_offset"]}) to read more.'
    )
  else:
    notice += "; reader tool unavailable)."

  payload: dict[str, JSONValue] = {
    "truncated": True,
    "tool": tool_name,
    **page,
    "notice": notice,
  }
  return ToolResult(
    tool_call_id=result.tool_call_id,
    content=payload,
    is_error=result.is_error,
  ), record


def truncated_output_id(result: ToolResult) -> str | None:
  """Read the reference emitted by truncate_tool_result from a persisted tool result."""
  match result.content:
    case {"truncated": True, "output_id": str(output_id)}:
      return output_id
  return None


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
  return record.page(offset=input.offset, limit=min(input.limit, config.max_page_chars))


def build_read_tool_output_bound_tool(
  read_tool_output: Callable[[ReadToolOutputInput], JSONValue],
) -> BoundAgentTool[ReadToolOutputInput]:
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
    handler=read_tool_output,
    truncate_output=False,
  )
