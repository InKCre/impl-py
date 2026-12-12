import time
from collections.abc import Sequence
from dataclasses import dataclass

import pydantic
from opentelemetry import trace
from opentelemetry.trace import INVALID_SPAN

from inkcre_core.libs.obsrv.telemetry import is_enabled
from inkcre_core.schemas.ai import (
  AssistantMessage,
  FunctionTool,
  JSONValue,
  Message,
  ToolCall,
  ToolChoice,
  UserContentPart,
)

from ..contracts import AIOutputContractError
from ..main import AIManager
from ..telemetry import record_response_usage
from .openai_compatible import (
  OpenAICompatibleConfig,
  OpenAICompatibleDialect,
  parse_tool_call,
)


@dataclass
class _StreamCall:
  id: str = ""
  name: str = ""
  arguments: str = ""


@AIManager.register_dialect(
  "core.alibaba-model-studio.v1",
  description="Alibaba Model Studio OpenAI-compatible multimodal chat protocol.",
  config_model=OpenAICompatibleConfig,
)
class AlibabaModelStudioDialect(OpenAICompatibleDialect):
  """Translate canonical chat through Model Studio's multimodal extensions."""

  supported_features = {"chat": frozenset({"tool_calling"})}
  supported_input_modalities = {
    "embedding": frozenset({"text"}),
    "chat": frozenset({"text", "image", "audio", "video"}),
  }

  @classmethod
  def _content_part(cls, part: UserContentPart) -> dict[str, JSONValue]:
    if part.type == "video":
      return {"type": "video_url", "video_url": {"url": cls._url_or_inline_data(part)}}
    if part.type == "audio":
      return {
        "type": "input_audio",
        "input_audio": {
          "data": cls._url_or_inline_data(part),
          "format": part.mime_type.removeprefix("audio/"),
        },
      }
    return super()._content_part(part)

  async def chat(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    messages: Sequence[Message],
    tools: Sequence[FunctionTool],
    tool_choice: ToolChoice | None,
  ) -> AssistantMessage:
    client = self._client_factory(self._config(config))
    span = trace.get_current_span() if is_enabled() else INVALID_SPAN
    span.set_attribute("gen_ai.request.stream", True)
    started = time.monotonic()
    usage = None
    finish_reasons: list[str] = []
    first_chunk = True
    try:
      stream = await client.chat.completions.create(
        model=native_model_id,
        messages=self._message_params(messages),
        stream=True,
        stream_options={"include_usage": True},
        modalities=["text"],
        **self._tool_options(tools, tool_choice),
      )
      text_parts: list[str] = []
      calls: dict[int, _StreamCall] = {}
      async for chunk in stream:
        if first_chunk:
          span.set_attribute(
            "gen_ai.response.time_to_first_chunk", time.monotonic() - started
          )
          first_chunk = False
        usage = chunk.usage or usage
        if not chunk.choices:
          continue
        if chunk.choices[0].finish_reason is not None:
          finish_reasons = [chunk.choices[0].finish_reason]
        delta = chunk.choices[0].delta
        if isinstance(delta.content, str):
          text_parts.append(delta.content)
        for call in delta.tool_calls or ():
          current = calls.setdefault(call.index, _StreamCall())
          current.id = call.id or current.id
          if call.function is not None:
            current.name += call.function.name or ""
            current.arguments += call.function.arguments or ""
    finally:
      record_response_usage("chat", usage, finish_reasons)
      await client.close()

    parsed_calls: list[ToolCall] = []
    for index in sorted(calls):
      call = calls[index]
      if not call.id or not call.name:
        raise AIOutputContractError("Alibaba chat stream returned an incomplete ToolCall")
      parsed_calls.append(parse_tool_call(call.id, call.name, call.arguments))
    content = "".join(text_parts) or None
    if content is None and not parsed_calls:
      raise AIOutputContractError("Alibaba chat stream returned no content or ToolCalls")
    return AssistantMessage(content=content, tool_calls=tuple(parsed_calls))
