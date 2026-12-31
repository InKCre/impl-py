from __future__ import annotations

from collections.abc import Callable
import json
import typing

import pydantic

from inkcre_core.schemas.ai import JSONValue, ToolResult

from .contracts import BoundAgentTool, ToolExecutionError


READ_TOOL_OUTPUT_TOOL = "read_tool_output"


class ToolOutputTruncationConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  enabled: bool = True
  max_chars: int = pydantic.Field(default=8_000, ge=100, le=200_000)
  max_page_chars: int = pydantic.Field(default=16_000, ge=100, le=200_000)
  expose_reader: typing.Literal["on_truncation", "always", "never"] = "on_truncation"


class ReadToolOutputInput(pydantic.BaseModel, extra="forbid", frozen=True):
  output_id: str = pydantic.Field(min_length=1)
  offset: int = pydantic.Field(default=0, ge=0)
  limit: int = pydantic.Field(default=8_000, ge=1, le=16_000)


class StoredToolOutput(pydantic.BaseModel, extra="forbid", frozen=True):
  output_id: str
  tool: str
  tool_call_id: str
  serialized: str
  total_chars: int
  total_lines: int
  is_json: bool

  def page(self, *, offset: int, limit: int) -> dict[str, JSONValue]:
    end = min(offset + limit, len(self.serialized))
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

  # Count and page exactly the same string. A nested JSON field may itself contain newlines.
  value = result.content
  text = (
    value
    if isinstance(value, str)
    else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
  )
  if len(text) <= config.max_chars:
    return result, None

  record = StoredToolOutput(
    output_id=allocate_output_id(),
    tool=tool_name,
    tool_call_id=result.tool_call_id,
    serialized=text,
    total_chars=len(text),
    total_lines=text.count("\n") + 1,
    is_json=not isinstance(value, str),
  )
  page = record.page(offset=0, limit=config.max_chars)
  notice = f"Tool output truncated ({page['returned_chars']}/{record.total_chars} chars"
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
  return BoundAgentTool.from_handler(
    READ_TOOL_OUTPUT_TOOL,
    ReadToolOutputInput,
    read_tool_output,
    description=(
      "Read a paginated character slice of a truncated tool output using its output_id "
      "and offset."
    ),
    truncate_output=False,
  )
