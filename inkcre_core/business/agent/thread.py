from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import inspect
from itertools import count
import json
import time
import uuid

import pydantic

from inkcre_core.business.ai import AIManager
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.libs.obsrv.telemetry import operation
from inkcre_core.schemas.ai import (
  AIModelID,
  AssistantMessage,
  FunctionTool,
  JSONValue,
  Message,
  NamedToolChoice,
  ToolCall,
  ToolChoice,
  ToolResult,
  ToolResultMessage,
  UserMessage,
)

from .compaction import (
  CompactionConfig,
  effective_compaction_budgets,
  estimate_messages_tokens,
  select_compaction_cut,
  summarize_for_compaction,
)
from .contracts import (
  AgentTurnActiveError,
  BoundAgentTool,
  ToolExecution,
  ToolExecutionError,
  check_cancelled,
)
from .debug import trace
from .persistence import ThreadState
from .session import CompactionEntry, build_llm_messages, new_entry_id
from .truncation import (
  READ_TOOL_OUTPUT_TOOL,
  ReadToolOutputInput,
  StoredToolOutput,
  ToolOutputTruncationConfig,
  build_read_tool_output_bound_tool,
  read_output_page,
  truncate_tool_result,
  truncated_output_id,
)


logger = DiagnosticLogger("inkcre.agent.thread")


type StepCommitted = Callable[
  [AssistantMessage, tuple[ToolExecution, ...]], UserMessage | None
]


@dataclass(frozen=True)
class AgentRuntimeConfig:
  truncation: ToolOutputTruncationConfig = ToolOutputTruncationConfig()
  compaction: CompactionConfig = CompactionConfig()


class TurnTermination(StrEnum):
  COMPLETED = "completed"
  MAX_MODEL_CALLS = "max_model_calls"


class Thread:
  """A task owns its history and tool outputs. Only one turn can run at a time."""

  def __init__(
    self,
    state: ThreadState,
    tools: tuple[BoundAgentTool, ...],
    *,
    runtime: AgentRuntimeConfig | None = None,
  ) -> None:
    if state.tools != tuple(tool.definition for tool in tools):
      raise ValueError("Agent tools must match the saved definitions")
    self.id = uuid.uuid4()
    self._state = state
    self._tools = {tool.definition.id: tool for tool in tools}
    self._runtime = runtime or AgentRuntimeConfig()
    self._output_reader_tool = build_read_tool_output_bound_tool(self._read_tool_output)
    self.current_turn: asyncio.Task[TurnTermination] | None = None
    self._aborting = False
    self._turn_index = 0
    self._model_calls = 0

  @property
  def messages(self) -> tuple[Message, ...]:
    return self._state.messages

  @property
  def snapshot(self) -> ThreadState:
    return self._state

  @property
  def model(self) -> AIModelID:
    return self._state.model

  @property
  def tools(self) -> tuple[FunctionTool, ...]:
    return self._state.tools

  @property
  def tool_choice(self) -> ToolChoice | None:
    return self._state.tool_choice

  @property
  def max_model_calls_per_turn(self) -> int:
    return self._state.max_model_calls_per_turn

  @property
  def tool_outputs(self) -> tuple[StoredToolOutput, ...]:
    return self._state.tool_outputs

  @property
  def context_window_tokens(self) -> int | None:
    return self._state.context_window_tokens

  def abort(self) -> bool:
    task = self.current_turn
    if task is None or not task.cancel():
      return False
    self._aborting = True
    return True

  def _check_abort(self) -> None:
    # A provider may swallow cancellation, including during a parallel tool batch.
    if self._aborting:
      raise asyncio.CancelledError
    check_cancelled()

  def _branch_tool_outputs(self) -> tuple[StoredToolOutput, ...]:
    if not self.tool_outputs:
      return ()
    # Providers can reuse a call ID on another branch. Match the exact spill as well.
    visible = {
      (result.tool_call_id, truncated_output_id(result))
      for message in self.messages
      if isinstance(message, ToolResultMessage)
      for result in message.results
    }
    return tuple(
      output
      for output in self.tool_outputs
      if (output.tool_call_id, output.output_id) in visible
    )

  def read_tool_output(
    self, *, output_id: str, offset: int = 0, limit: int = 8_000
  ) -> JSONValue:
    return self._read_tool_output(
      ReadToolOutputInput(output_id=output_id, offset=offset, limit=limit)
    )

  def _read_tool_output(self, input: ReadToolOutputInput) -> JSONValue:
    return read_output_page(self._branch_tool_outputs(), input, self._runtime.truncation)

  def start_turn(
    self,
    input: UserMessage,
    *,
    model_call_limit: int | None = None,
    on_step_committed: StepCommitted | None = None,
  ) -> asyncio.Task[TurnTermination]:
    """Publish completed batches synchronously, before the next model request.

    After a text reply the caller may request one more step within the same budget
    by returning a follow-up message. A callback failure fails this turn.
    """
    if self.current_turn is not None and not self.current_turn.done():
      raise AgentTurnActiveError(f"Thread {self.id} has an active turn")
    limit = self.max_model_calls_per_turn
    if model_call_limit is not None:
      if model_call_limit < 1:
        raise ValueError("Turn model-call limit must be positive")
      limit = min(limit, model_call_limit)
    self._aborting = False
    self.current_turn = asyncio.create_task(
      self._run_turn(input, limit, on_step_committed),
      name=f"agent-thread-{self.id}",
    )
    return self.current_turn

  def _trace_call(self, event: str, **details: object) -> None:
    trace(event, self.id, turn=self._turn_index, call=self._model_calls, **details)

  def _turn_attributes(self) -> dict[str, str | int]:
    return {"gen_ai.conversation.id": str(self.id), "inkcre.agent.turn": self._turn_index}

  def _step_attributes(self) -> dict[str, str | int]:
    return {**self._turn_attributes(), "inkcre.agent.model_call": self._model_calls}

  def _can_use_output_reader(self, *, has_output: bool) -> bool:
    mode = self._runtime.truncation.expose_reader
    return (
      (mode == "always" or (mode == "on_truncation" and has_output))
      and self.tool_choice != "none"
      and not any(tool.id == READ_TOOL_OUTPUT_TOOL for tool in self.tools)
    )

  def _model_tools(self) -> tuple[tuple[FunctionTool, ...], ToolChoice | None]:
    choice = self.tool_choice
    has_output = bool(self._branch_tool_outputs())
    if not self._can_use_output_reader(has_output=has_output):
      return self.tools, choice
    if (
      has_output
      and isinstance(choice, NamedToolChoice)
      and choice.tool != READ_TOOL_OUTPUT_TOOL
    ):
      choice = "auto"
    return (*self.tools, self._output_reader_tool.definition), choice

  async def _model_messages(self) -> tuple[Message, ...]:
    state = self._state
    messages = build_llm_messages(state.entries, state.leaf_id)
    config = self._runtime.compaction
    window = self.context_window_tokens
    if not config.enabled or window is None:
      return messages
    threshold, reserve, keep = effective_compaction_budgets(window, config)
    before = estimate_messages_tokens(messages)
    if before <= threshold:
      return messages
    plan = select_compaction_cut(
      state.entries,
      state.leaf_id,
      keep_recent_tokens=keep,
      min_messages_to_compact=config.min_messages_to_compact,
      tokens_before=before,
    )
    if plan is None:
      return messages
    try:
      summary = await summarize_for_compaction(
        self.model,
        plan,
        context_window_tokens=window,
        reserve_tokens=reserve,
        check_abort=self._check_abort,
      )
    except Exception:
      logger.warning(
        "Auto compaction summarization failed; skipping compaction", exc_info=True
      )
      return messages
    if summary is None:
      return messages
    entry = CompactionEntry(
      id=new_entry_id({e.id for e in state.entries}),
      parent_id=state.leaf_id,
      summary=summary,
      first_kept_entry_id=plan.first_kept_entry_id,
      tokens_before=before,
      compacted_count=len(plan.entries_to_summarize),
      details=plan.details,
    )
    self._state = state.with_history((*state.entries, entry), entry.id, state.tool_outputs)
    compacted = build_llm_messages(self._state.entries, self._state.leaf_id)
    trace(
      "agent.compaction.completed",
      self.id,
      turn=self._turn_index,
      reason="auto",
      tokens_before=before,
      tokens_after=estimate_messages_tokens(compacted),
      compacted_count=entry.compacted_count,
    )
    return compacted

  async def _run_turn(
    self, input: UserMessage, model_call_limit: int, on_step_committed: StepCommitted | None
  ) -> TurnTermination:
    self._turn_index += 1
    self._model_calls = 0
    with operation("agent.turn", attributes=self._turn_attributes()) as observation:
      started = time.monotonic()
      trace(
        "agent.turn.started",
        self.id,
        turn=self._turn_index,
        input=input,
        model=self.model,
        max_model_calls=model_call_limit,
      )

      def finish(outcome: str, **details: object) -> None:
        observation.set_attribute("inkcre.agent.outcome", outcome)
        trace(
          "agent.turn.finished",
          self.id,
          turn=self._turn_index,
          model_calls=self._model_calls,
          outcome=outcome,
          elapsed_seconds=time.monotonic() - started,
          **details,
        )

      try:
        outcome = await self._execute_turn(input, model_call_limit, on_step_committed)
      except asyncio.CancelledError:
        finish("cancelled")
        raise
      except Exception as error:
        finish("failed", error=error)
        raise
      finish(outcome.value)
      observation.set_attribute("inkcre.agent.model_calls", self._model_calls)
      return outcome

  async def _execute_turn(
    self, input: UserMessage, model_call_limit: int, on_step_committed: StepCommitted | None
  ) -> TurnTermination:
    self._check_abort()
    self._state = self._state.discard_pending_call().append(input)
    while self._model_calls < model_call_limit:
      llm_messages = await self._model_messages()
      self._check_abort()
      self._model_calls += 1
      with operation("agent.step", attributes=self._step_attributes()):
        self._trace_call("agent.model.started")
        started = time.monotonic()
        tools, choice = self._model_tools()
        assistant = await AIManager.chat(self.model, llm_messages, tools, choice)
        self._trace_call(
          "agent.model.completed",
          response=assistant,
          elapsed_seconds=time.monotonic() - started,
        )
        self._check_abort()
        executions = await self._commit_step(assistant)
        follow_up = (
          on_step_committed(assistant, executions)
          if on_step_committed is not None
          else None
        )
        self._check_abort()
        if not assistant.tool_calls:
          if follow_up is None:
            return TurnTermination.COMPLETED
          if self._model_calls < model_call_limit:
            self._state = self._state.append(follow_up)
    return TurnTermination.MAX_MODEL_CALLS

  async def _commit_step(self, assistant: AssistantMessage) -> tuple[ToolExecution, ...]:
    """Make the assistant request, all results and any spilled pages visible together."""
    if not assistant.tool_calls:
      self._state = self._state.append(assistant)
      return ()
    executions, outputs = await self._execute_tool_batch(assistant)
    self._check_abort()
    batch = ToolResultMessage(results=tuple(item.result for item in executions))
    self._state = self._state.append(assistant, batch, outputs=outputs)
    return executions

  def _tool_output_id_allocator(self) -> Callable[[], str]:
    highest = max(
      (
        int(suffix)
        for output in self.tool_outputs
        if (suffix := output.output_id.removeprefix("out_")) != output.output_id
        and suffix.isascii()
        and suffix.isdecimal()
      ),
      default=0,
    )
    sequence = count(highest + 1)
    return lambda: f"out_{next(sequence)}"

  async def _execute_tool_batch(
    self,
    assistant: AssistantMessage,
  ) -> tuple[tuple[ToolExecution, ...], tuple[StoredToolOutput, ...]]:
    allocate_output_id = self._tool_output_id_allocator()
    tasks = tuple(
      asyncio.create_task(
        self._execute_tool_call(call, allocate_output_id),
        name=f"agent-tool-{call.tool}-{call.id}",
      )
      for call in assistant.tool_calls
    )
    try:
      outcomes = await asyncio.gather(*tasks)
    except BaseException:
      for task in tasks:
        task.cancel()
      await asyncio.gather(*tasks, return_exceptions=True)
      raise
    return (
      tuple(execution for execution, _ in outcomes),
      tuple(output for _, output in outcomes if output is not None),
    )

  async def _execute_tool_call(
    self, call: ToolCall, allocate_output_id: Callable[[], str]
  ) -> tuple[ToolExecution, StoredToolOutput | None]:
    with operation(
      "agent.tool",
      attributes={
        "gen_ai.operation.name": "execute_tool",
        **self._step_attributes(),
        "inkcre.agent.tool_call.id_hash": hashlib.sha256(
          call.id.encode(errors="replace")
        ).hexdigest(),
      },
    ) as observation:
      tool = self._resolve_tool(call.tool)
      if tool is not None:
        observation.set_attribute("gen_ai.tool.name", tool.definition.id)
      self._trace_call(
        "agent.tool.started",
        tool_call=call,
      )
      self._check_abort()
      started = time.monotonic()
      try:
        execution, output = await self._invoke_tool_call(call, tool, allocate_output_id)
      except asyncio.CancelledError:
        observation.set_attribute("inkcre.agent.outcome", "cancelled")
        self._trace_call(
          "agent.tool.cancelled",
          tool_call_id=call.id,
          tool=call.tool,
          elapsed_seconds=time.monotonic() - started,
        )
        raise
      elapsed = time.monotonic() - started
      result = execution.result
      self._trace_call(
        "agent.tool.completed",
        tool=call.tool,
        result=result,
        elapsed_seconds=elapsed,
      )
      self._check_abort()
      observation.set_attribute(
        "inkcre.agent.outcome", "error" if result.is_error else "completed"
      )
      if result.is_error:
        observation.set_attribute("error.type", "ToolResultError")
        observation.outcome = "error"
      return execution, output

  def _resolve_tool(self, tool_id: str) -> BoundAgentTool | None:
    tool = self._tools.get(tool_id)
    if tool is not None:
      return tool
    if tool_id == READ_TOOL_OUTPUT_TOOL and self._can_use_output_reader(
      has_output=bool(self._branch_tool_outputs())
    ):
      return self._output_reader_tool
    return None

  async def _invoke_tool_call[Input: pydantic.BaseModel](
    self,
    call: ToolCall,
    tool: BoundAgentTool[Input] | None,
    allocate_output_id: Callable[[], str],
  ) -> tuple[ToolExecution, StoredToolOutput | None]:
    def failure(content: JSONValue) -> ToolResult:
      return ToolResult(tool_call_id=call.id, content=content, is_error=True)

    if tool is None:
      return ToolExecution(
        call, failure({"error": "unknown_tool", "tool": call.tool})
      ), None

    successful_input = None
    try:
      tool_input = tool.input_model.model_validate(call.arguments)
    except pydantic.ValidationError as error:
      result = failure(json.loads(error.json(include_input=False)))
    else:
      try:
        value = tool.handler(tool_input)
        content = await value if inspect.isawaitable(value) else value
        self._check_abort()
        result = ToolResult(tool_call_id=call.id, content=content)
        successful_input = tool_input
      except ToolExecutionError as error:
        result = failure(error.content)
      except Exception as error:
        self._trace_call(
          "agent.tool.exception",
          tool_call_id=call.id,
          tool=call.tool,
          error=error,
        )
        logger.exception("Unexpected Agent Tool failure", extra={"tool": call.tool})
        result = failure({"error": "tool_execution_failed"})

    result, output = truncate_tool_result(
      call.tool,
      result,
      allocate_output_id,
      self._runtime.truncation,
      truncate_output=tool.truncate_output,
      # The notice describes the next model call, after this output is committed.
      reader_available=self._can_use_output_reader(has_output=True),
    )
    return ToolExecution(call, result, successful_input), output
