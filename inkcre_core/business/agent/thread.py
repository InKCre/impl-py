from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from enum import StrEnum
from functools import partial
import hashlib
import inspect
from itertools import count
import json
import time
import typing

import pydantic

from inkcre_core.business.ai import AIManager
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.libs.obsrv.telemetry import operation, record_safely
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
  effective_compaction_budgets,
  estimate_messages_tokens,
  select_compaction_cut,
  summarize_branch,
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
from .events import (
  AgentEndEvent,
  AgentEvent,
  AgentEventListener,
  AgentStartEvent,
  CompactionEndEvent,
  CompactionStartEvent,
  FollowUpAppliedEvent,
  MessageEndEvent,
  MessageStartEvent,
  SteeringAppliedEvent,
  ToolExecutionEndEvent,
  ToolExecutionStartEvent,
  TurnEndEvent,
  TurnStartEvent,
)
from .hooks import AgentRuntimeConfig
from .persistence import ThreadID, ThreadPersistenceBackend, ThreadState
from .session import (
  BranchSummaryEntry,
  CompactionEntry,
  CustomEntry,
  SessionEntry,
  build_llm_messages,
  get_branch,
  messages_from_branch,
  new_entry_id,
)
from .truncation import (
  READ_TOOL_OUTPUT_TOOL,
  ReadToolOutputInput,
  StoredToolOutput,
  build_read_tool_output_bound_tool,
  read_output_page,
  truncate_tool_result,
  truncated_output_id,
)


logger = DiagnosticLogger("inkcre.agent.thread")


type StepCommitted = Callable[[AssistantMessage, tuple[ToolExecution, ...]], None]


class TurnTermination(StrEnum):
  COMPLETED = "completed"
  MAX_MODEL_CALLS = "max_model_calls"


class Thread:
  """One persisted Agent-definition snapshot with at most one active Turn."""

  def __init__(
    self,
    thread_id: ThreadID,
    state: ThreadState,
    persistence: ThreadPersistenceBackend,
    tools: tuple[BoundAgentTool, ...],
    *,
    runtime: AgentRuntimeConfig | None = None,
  ) -> None:
    self.id = thread_id
    self._state = state
    self._persistence = persistence
    self._tools = {tool.definition.id: tool for tool in tools}
    self._runtime = runtime or AgentRuntimeConfig()
    self._output_reader_tool = build_read_tool_output_bound_tool(self._read_tool_output)
    self._listeners: dict[object, AgentEventListener] = {}
    self._steering_queue: deque[UserMessage] = deque()
    self._follow_up_queue: deque[UserMessage] = deque()
    self.current_turn: asyncio.Task[TurnTermination] | None = None
    self._activity: typing.Literal["editing", "running", "aborting"] | None = None
    self._turn_index = 0
    self._model_calls = 0

  @property
  def messages(self) -> tuple[Message, ...]:
    return self._state.messages

  @property
  def entries(self) -> tuple[SessionEntry, ...]:
    return self._state.entries

  @property
  def leaf_id(self) -> str | None:
    return self._state.leaf_id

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

  @property
  def runtime(self) -> AgentRuntimeConfig:
    return self._runtime

  def subscribe(self, listener: AgentEventListener) -> Callable[[], None]:
    """Deliver private snapshots synchronously. Listeners must return immediately.

    For async processing, subscribe with your own queue's put_nowait and own
    its capacity, consumer and shutdown. Use on_step_committed for results.
    """
    key = object()
    self._listeners[key] = listener

    def unsubscribe() -> None:
      self._listeners.pop(key, None)

    return unsubscribe

  def steer(self, message: UserMessage) -> None:
    self._steering_queue.append(message)

  def follow_up(self, message: UserMessage) -> None:
    self._follow_up_queue.append(message)

  def abort(self) -> bool:
    """Stop a running turn. Its outcome is final before agent_end is delivered."""
    task = self.current_turn
    if self._activity not in ("running", "aborting") or task is None or not task.cancel():
      return False
    self._activity = "aborting"
    return True

  def _check_abort(self) -> None:
    # A synchronous callback need not yield, and a provider can swallow cancellation.
    if self._activity == "aborting":
      raise asyncio.CancelledError
    if self._activity is not None:
      check_cancelled()

  async def _resolve[T](self, value: typing.Awaitable[T] | T) -> T:
    result = await value if inspect.isawaitable(value) else value
    self._check_abort()
    return result

  def get_branch(self) -> tuple[SessionEntry, ...]:
    return get_branch(self.entries, self.leaf_id)

  async def refresh(self) -> ThreadState:
    """Refresh the local view from the persistence authority."""
    self._state = await self._persistence.read(self.id)
    return self._state

  async def append_custom(self, custom_type: str, data: JSONValue = None) -> CustomEntry:
    existing = {entry.id for entry in self.entries}
    entry = CustomEntry(
      id=new_entry_id(existing),
      parent_id=self.leaf_id,
      custom_type=custom_type,
      data=data,
    )
    self._state = await self._persistence.append_entries(self.id, (entry,))
    return entry

  def _branch_tool_outputs(
    self, entries: tuple[SessionEntry, ...] | None = None
  ) -> tuple[StoredToolOutput, ...]:
    if not self.tool_outputs:
      return ()
    messages = self.messages if entries is None else messages_from_branch(entries)
    # Providers can reuse a call ID on another branch. Match the exact spill as well.
    visible = {
      (result.tool_call_id, truncated_output_id(result))
      for message in messages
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

  def _ensure_idle(self) -> None:
    if self._activity == "editing" or (
      self.current_turn is not None and not self.current_turn.done()
    ):
      raise AgentTurnActiveError(f"Thread {self.id} has an active Turn or state update")

  async def branch(
    self,
    entry_id: str,
    *,
    summarize_abandoned: bool = False,
    custom_instructions: str | None = None,
  ) -> str | None:
    self._ensure_idle()
    self._activity = "editing"
    try:
      target = get_branch(self.entries, entry_id)
      abandoned = ()
      if summarize_abandoned:
        new_ids = {entry.id for entry in target}
        abandoned = tuple(entry for entry in self.get_branch() if entry.id not in new_ids)
      if not abandoned:
        self._state = await self._persistence.set_leaf(self.id, entry_id)
        return self.leaf_id

      summary = await summarize_branch(
        self.model,
        abandoned,
        custom_instructions=custom_instructions,
        context_window_tokens=self.context_window_tokens,
        reserve_tokens=self._runtime.compaction.reserve_tokens,
      )
      existing = {entry.id for entry in self.entries}
      summary_entry = BranchSummaryEntry(
        id=new_entry_id(existing),
        parent_id=entry_id,
        from_entry_id=abandoned[-1].id,
        summary=summary,
      )
      self._state = await self._persistence.append_entries(self.id, (summary_entry,))
      return self.leaf_id
    finally:
      self._activity = None

  async def fork(
    self,
    entry_id: str | None = None,
    *,
    runtime: AgentRuntimeConfig | None = None,
  ) -> Thread:
    target_leaf = self.leaf_id if entry_id is None else entry_id
    branch_entries = get_branch(self.entries, target_leaf)
    state = self._state.with_history(
      branch_entries, target_leaf, self._branch_tool_outputs(branch_entries)
    )
    thread_id, persisted = await self._persistence.create(state)
    return Thread(
      thread_id,
      persisted,
      self._persistence,
      tuple(self._tools.values()),
      runtime=runtime or self._runtime,
    )

  async def compact(
    self,
    *,
    custom_instructions: str | None = None,
    min_messages_to_compact: int = 1,
  ) -> CompactionEntry | None:
    self._ensure_idle()
    self._activity = "editing"
    try:
      llm_messages = build_llm_messages(self.entries, self.leaf_id)
      tokens_before = estimate_messages_tokens(llm_messages)
      return await self._run_compaction(
        reason="manual",
        min_messages_to_compact=min_messages_to_compact,
        tokens_before=tokens_before,
        custom_instructions=custom_instructions,
      )
    finally:
      self._activity = None

  def start_turn(
    self,
    input: UserMessage,
    *,
    model_call_limit: int | None = None,
    on_step_committed: StepCommitted | None = None,
  ) -> asyncio.Task[TurnTermination]:
    """Run a turn. Apply the caller's business decision after each persisted step.

    The callback runs synchronously before event delivery and the next model call.
    Its failure propagates to the caller, unlike a diagnostic listener failure.
    """
    self._ensure_idle()
    limit = self.max_model_calls_per_turn
    if model_call_limit is not None:
      if model_call_limit < 1:
        raise ValueError("Turn model-call limit must be positive")
      limit = min(limit, model_call_limit)
    self._activity = "running"
    self.current_turn = asyncio.create_task(
      self._run_turn(input, limit, on_step_committed),
      name=f"agent-thread-{self.id}",
    )
    return self.current_turn

  def _checkpoint[**P](
    self, build: Callable[P, AgentEvent], /, *args: P.args, **kwargs: P.kwargs
  ) -> None:
    """Check cancellation at the same turn boundaries with or without observers."""
    if self._listeners or self._runtime.extensions:
      event = record_safely(build, *args, **kwargs)
      if event is not None:
        self._notify(event)
    self._check_abort()

  def _notify(self, event: AgentEvent) -> None:
    extensions = (partial(hook.on_event, self) for hook in self._runtime.extensions)
    for listener in (*self._listeners.values(), *extensions):
      try:
        result = listener(event.model_copy(deep=True))
        if not inspect.isawaitable(result):
          continue
        # Discard only an unstarted coroutine from a legacy async callback.
        if (
          inspect.iscoroutine(result)
          and inspect.getcoroutinestate(result) == inspect.CORO_CREATED
        ):
          result.close()
        logger.warning("Agent listeners must be synchronous. Use queue.put_nowait.")
      except (Exception, asyncio.CancelledError):
        logger.exception("Agent event listener failed", extra={"event": event.type})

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

  async def _apply_queued(
    self,
    queue: deque[UserMessage],
    mode: typing.Literal["one-at-a-time", "all"],
    event: type[SteeringAppliedEvent | FollowUpAppliedEvent],
  ) -> None:
    messages = (queue[0],) if mode == "one-at-a-time" else tuple(queue)
    self._state = await self._persistence.append(self.id, messages)
    # New input may have arrived during the write. Remove only the committed prefix.
    for _ in messages:
      queue.popleft()
    self._checkpoint(lambda: event(thread_id=self.id, message_count=len(messages)))

  async def _run_compaction(
    self,
    *,
    reason: typing.Literal["auto", "manual"],
    min_messages_to_compact: int,
    tokens_before: int,
    custom_instructions: str | None = None,
  ) -> CompactionEntry | None:
    effective_keep = self._runtime.compaction.keep_recent_tokens
    if self.context_window_tokens is not None:
      _, _, effective_keep = effective_compaction_budgets(
        self.context_window_tokens, self._runtime.compaction
      )
    plan = select_compaction_cut(
      self.entries,
      self.leaf_id,
      keep_recent_tokens=effective_keep,
      min_messages_to_compact=min_messages_to_compact,
      tokens_before=tokens_before,
    )
    if plan is None:
      return None

    self._checkpoint(
      CompactionStartEvent, thread_id=self.id, reason=reason, tokens_before=tokens_before
    )

    def finished(entry_id: str | None = None, tokens_after: int = tokens_before) -> None:
      self._checkpoint(
        CompactionEndEvent,
        thread_id=self.id,
        reason=reason,
        compacted=entry_id is not None,
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        entry_id=entry_id,
      )

    summary_override: str | None = None
    details = plan.details
    for extension in self._runtime.extensions:
      override = await self._resolve(extension.before_compact(self, plan))
      if override is not None:
        if override.cancel:
          finished()
          return None
        if override.summary is not None:
          summary_override = override.summary
        if override.details is not None:
          details = override.details

    if summary_override is not None:
      summary: str | None = summary_override.strip() or None
    else:
      try:
        summary = await summarize_for_compaction(
          self.model,
          plan,
          custom_instructions=custom_instructions,
          context_window_tokens=self.context_window_tokens,
          reserve_tokens=self._runtime.compaction.reserve_tokens,
          check_abort=self._check_abort,
        )
      except Exception:
        if reason == "manual":
          finished()
          raise
        logger.warning(
          "Auto compaction summarization failed; skipping compaction", exc_info=True
        )
        summary = None

    if summary is None:
      finished()
      return None

    existing = {entry.id for entry in self.entries}
    entry = CompactionEntry(
      id=new_entry_id(existing),
      parent_id=self.leaf_id,
      summary=summary,
      first_kept_entry_id=plan.first_kept_entry_id,
      tokens_before=tokens_before,
      compacted_count=len(plan.entries_to_summarize),
      details=details,
    )
    self._state = await self._persistence.append_entries(self.id, (entry,))
    tokens_after = estimate_messages_tokens(build_llm_messages(self.entries, self.leaf_id))
    finished(entry.id, tokens_after)
    trace(
      "agent.compaction.completed",
      self.id,
      turn=self._turn_index,
      reason=reason,
      tokens_before=tokens_before,
      tokens_after=tokens_after,
      compacted_count=entry.compacted_count,
    )
    return entry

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
        self._activity = None
        observation.set_attribute("inkcre.agent.outcome", outcome)
        self._checkpoint(
          AgentEndEvent,
          thread_id=self.id,
          turn_index=self._turn_index,
          termination=outcome,
          model_calls=self._model_calls,
        )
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
    self._state = await self._persistence.discard_trailing_incomplete_tool_calls(self.id)
    self._check_abort()

    effective_input = input
    for extension in self._runtime.extensions:
      updated = await self._resolve(extension.before_agent_start(self, effective_input))
      if updated is not None:
        effective_input = updated

    self._state = await self._persistence.append(self.id, (effective_input,))
    self._checkpoint(AgentStartEvent, thread_id=self.id, turn_index=self._turn_index)

    while self._model_calls < model_call_limit:
      llm_messages = build_llm_messages(self.entries, self.leaf_id)
      if self._runtime.compaction.enabled and self.context_window_tokens is not None:
        tokens_before = estimate_messages_tokens(llm_messages)
        threshold, _, _ = effective_compaction_budgets(
          self.context_window_tokens, self._runtime.compaction
        )
        if tokens_before > threshold:
          compacted = await self._run_compaction(
            reason="auto",
            min_messages_to_compact=self._runtime.compaction.min_messages_to_compact,
            tokens_before=tokens_before,
          )
          if compacted is not None:
            llm_messages = build_llm_messages(self.entries, self.leaf_id)

      for extension in self._runtime.extensions:
        transformed = await self._resolve(extension.transform_context(self, llm_messages))
        if transformed is not None:
          llm_messages = transformed

      self._model_calls += 1
      self._checkpoint(
        TurnStartEvent,
        thread_id=self.id,
        turn_index=self._turn_index,
        step=self._model_calls,
      )
      with operation("agent.step", attributes=self._step_attributes()):
        self._trace_call("agent.model.started")
        self._checkpoint(
          MessageStartEvent, thread_id=self.id, role="assistant", step=self._model_calls
        )
        started = time.monotonic()
        tools, choice = self._model_tools()
        assistant = await AIManager.chat(self.model, llm_messages, tools, choice)
        self._trace_call(
          "agent.model.completed",
          response=assistant,
          elapsed_seconds=time.monotonic() - started,
        )
        self._checkpoint(
          MessageEndEvent, thread_id=self.id, message=assistant, step=self._model_calls
        )
        await self._commit_step(assistant, on_step_committed)
        if not assistant.tool_calls:
          if not self._steering_queue and not self._follow_up_queue:
            return TurnTermination.COMPLETED
          if self._model_calls >= model_call_limit:
            return TurnTermination.MAX_MODEL_CALLS

        if self._steering_queue:
          await self._apply_queued(
            self._steering_queue, self._runtime.steering_mode, SteeringAppliedEvent
          )
        elif not assistant.tool_calls:
          await self._apply_queued(
            self._follow_up_queue, self._runtime.follow_up_mode, FollowUpAppliedEvent
          )
    return TurnTermination.MAX_MODEL_CALLS

  async def _commit_step(
    self, assistant: AssistantMessage, on_step_committed: StepCommitted | None
  ) -> None:
    """Publish one completed step only after its messages and outputs are stored."""
    messages: tuple[Message, ...] = (assistant,)
    executions: tuple[ToolExecution, ...] = ()
    outputs: tuple[StoredToolOutput, ...] = ()
    if assistant.tool_calls:
      executions, outputs = await self._execute_tool_batch(assistant)
      messages += (ToolResultMessage(results=tuple(item.result for item in executions)),)
    self._state = await self._persistence.append(self.id, messages, tool_outputs=outputs)
    if on_step_committed is not None:
      on_step_committed(assistant, executions)
      self._check_abort()
    self._checkpoint(
      TurnEndEvent,
      thread_id=self.id,
      turn_index=self._turn_index,
      step=self._model_calls,
      tool_call_count=len(executions),
    )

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
      self._checkpoint(ToolExecutionStartEvent, thread_id=self.id, tool_call=call)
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
      self._checkpoint(
        ToolExecutionEndEvent,
        thread_id=self.id,
        tool_call=execution.call,
        result=result,
        truncated=output is not None,
        elapsed_seconds=elapsed,
      )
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

    for extension in self._runtime.extensions:
      decision = await self._resolve(extension.before_tool_call(self, call))
      if decision is None:
        continue
      if decision.action == "block":
        reason: JSONValue = decision.error
        if reason is None:
          reason = {"error": "blocked_by_extension", "tool": call.tool}
        return ToolExecution(call, failure(reason)), None
      if decision.action == "modify" and decision.arguments is not None:
        call = ToolCall(id=call.id, tool=call.tool, arguments=decision.arguments)

    successful_input = None
    try:
      tool_input = tool.input_model.model_validate(call.arguments)
    except pydantic.ValidationError as error:
      result = failure(json.loads(error.json(include_input=False)))
    else:
      try:
        content = await self._resolve(tool.handler(tool_input))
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

    for extension in self._runtime.extensions:
      updated = await self._resolve(extension.after_tool_call(self, call, result))
      if updated is not None:
        result = updated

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
