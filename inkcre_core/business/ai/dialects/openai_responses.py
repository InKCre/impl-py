import typing
from collections.abc import Callable, Sequence

from openai import AsyncOpenAI, omit
from openai.types.responses import (
  Response,
  ResponseInputContentParam,
  ResponseInputParam,
  ToolParam,
)
from openai.types.responses.response_create_params import ToolChoice as ResponsesToolChoice
from openai.types.responses.response_input_param import ResponseInputItemParam
from openai.types.shared_params import Reasoning

from inkcre_core.schemas.ai import (
  AssistantMessage,
  FunctionTool,
  ImageContentPart,
  Message,
  NamedToolChoice,
  OCRResult,
  ToolCall,
  ToolChoice,
  UserContentPart,
)
from inkcre_core.schemas.ai.chat import AssistantContinuation
from inkcre_core.schemas.info_base.main import Vector

from ..contracts import (
  AICapabilityUnavailableError,
  AIDialectAdapter,
  AIInputUnavailableError,
  AIOutputContractError,
)
from ..main import AIManager
from .openai_compatible import (
  OpenAICompatibleConfig,
  _OpenAIClient,
  tool_arguments,
  tool_output,
  openai_request,
  parse_tool_call,
)


_DIALECT = "core.openai-responses.v1"


class OpenAIResponsesConfig(OpenAICompatibleConfig):
  """Connection and reasoning options for one OpenAI Responses provider."""

  reasoning_effort: (
    typing.Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None
  ) = None


OpenAIResponsesClientFactory: typing.TypeAlias = Callable[
  [OpenAIResponsesConfig], AsyncOpenAI
]


@AIManager.register_dialect(_DIALECT)
class OpenAIResponsesDialect(
  _OpenAIClient[OpenAIResponsesConfig], AIDialectAdapter[OpenAIResponsesConfig]
):
  """Translate canonical chat and replay provider items for stateless reasoning."""

  supported_features = {
    "chat": frozenset({"tool_calling"}),
    "transcription": frozenset({"timestamps"}),
  }
  supported_input_modalities = {
    "chat": frozenset({"text", "image"}),
    "transcription": frozenset({"audio"}),
    "ocr": frozenset({"image"}),
  }

  async def embed(
    self,
    config: OpenAIResponsesConfig,
    native_model_id: str,
    inputs: Sequence[str],
    dimensions: int,
  ) -> tuple[Vector, ...]:
    raise AICapabilityUnavailableError("OpenAI Responses does not support embeddings")

  @staticmethod
  def _content_part(part: UserContentPart) -> ResponseInputContentParam:
    if part.type == "text":
      return {"type": "input_text", "text": part.text}
    if part.type == "image":
      return {
        "type": "input_image",
        "image_url": _OpenAIClient._url_or_inline_data(part),
        "detail": "auto",
      }
    raise AIInputUnavailableError(f"OpenAI Responses cannot convey {part.type!r} input")

  @classmethod
  def _input_items(cls, messages: Sequence[Message]) -> ResponseInputParam:
    items: ResponseInputParam = []
    for message in messages:
      if message.type == "system":
        items.append({"role": "system", "content": message.content})
      elif message.type == "user":
        items.append(
          {"role": "user", "content": [cls._content_part(part) for part in message.content]}
        )
      elif message.type == "assistant":
        continuation = message.continuation
        if continuation is not None and continuation.dialect == _DIALECT:
          items.extend(typing.cast(Sequence[ResponseInputItemParam], continuation.items))
          continue
        if message.content is not None:
          items.append({"role": "assistant", "content": message.content})
        items.extend(
          {
            "type": "function_call",
            "call_id": call.id,
            "name": call.tool,
            "arguments": tool_arguments(call),
          }
          for call in message.tool_calls
        )
      elif message.type == "tool_result":
        items.extend(
          {
            "type": "function_call_output",
            "call_id": result.tool_call_id,
            "output": tool_output(result),
          }
          for result in message.results
        )
      else:
        typing.assert_never(message)
    return items

  @staticmethod
  def _tool_choice(tool_choice: ToolChoice) -> ResponsesToolChoice:
    if isinstance(tool_choice, NamedToolChoice):
      return {"type": "function", "name": tool_choice.tool}
    return tool_choice

  @staticmethod
  def _finish_reason(response: Response) -> str:
    if response.status == "completed":
      return (
        "tool_calls"
        if any(item.type == "function_call" for item in response.output)
        else "stop"
      )
    if response.status == "incomplete" and response.incomplete_details is not None:
      if response.incomplete_details.reason == "max_output_tokens":
        return "length"
      if response.incomplete_details.reason == "content_filter":
        return "content_filter"
    return "other"

  @staticmethod
  def _assistant_message(response: Response) -> AssistantMessage:
    if response.status != "completed":
      raise AIOutputContractError(f"OpenAI Responses did not complete: {response.status!r}")
    if not response.output:
      raise AIOutputContractError("OpenAI Responses returned no output items")

    calls: list[ToolCall] = []
    for item in response.output:
      if item.type == "function_call":
        calls.append(parse_tool_call(item.call_id, item.name, item.arguments))
      elif item.type == "reasoning":
        if not item.encrypted_content:
          raise AIOutputContractError(
            "OpenAI Responses reasoning item has no encrypted content"
          )
      elif item.type != "message":
        raise AIOutputContractError(
          f"Unsupported OpenAI Responses output item: {item.type!r}"
        )

    return AssistantMessage(
      content=response.output_text or None,
      tool_calls=tuple(calls),
      continuation=AssistantContinuation(
        dialect=_DIALECT,
        items=tuple(
          item.model_dump(mode="json", exclude_unset=True) for item in response.output
        ),
      ),
    )

  async def chat(
    self,
    config: OpenAIResponsesConfig,
    native_model_id: str,
    messages: Sequence[Message],
    tools: Sequence[FunctionTool],
    tool_choice: ToolChoice | None,
  ) -> AssistantMessage:
    response = await self._respond(
      config, native_model_id, messages, tools=tools, tool_choice=tool_choice
    )
    return self._assistant_message(response)

  async def ocr(
    self,
    config: OpenAIResponsesConfig,
    native_model_id: str,
    image: ImageContentPart,
    *,
    prompt: str | None = None,
  ) -> OCRResult:
    response = await self._respond(
      config,
      native_model_id,
      self._ocr_messages(image, prompt),
      capability="ocr",
    )
    if response.status != "completed":
      raise AIOutputContractError(f"OpenAI Responses did not complete: {response.status!r}")
    return OCRResult(text=response.output_text.strip())

  async def _respond(  # noqa: PLR0913
    self,
    config: OpenAIResponsesConfig,
    native_model_id: str,
    messages: Sequence[Message],
    *,
    tools: Sequence[FunctionTool] = (),
    tool_choice: ToolChoice | None = None,
    capability: typing.Literal["chat", "ocr"] = "chat",
  ) -> Response:
    items = self._input_items(messages)
    tool_params: list[ToolParam] = [
      {
        "type": "function",
        "name": tool.id,
        "description": tool.description,
        "parameters": dict(tool.input_schema),
        # Canonical Tools can declare optional parameters and open objects.
        "strict": False,
      }
      for tool in tools
    ]
    # Newer model effort values are accepted on the wire by the pinned SDK.
    reasoning = (
      omit
      if config.reasoning_effort is None
      else typing.cast(Reasoning, {"effort": config.reasoning_effort})
    )

    client = self._client_factory(config)
    async with openai_request(client, capability) as observation:
      response = await client.responses.create(
        model=native_model_id,
        input=items,
        tools=tool_params or omit,
        tool_choice=omit if tool_choice is None else self._tool_choice(tool_choice),
        reasoning=reasoning,
        store=False,
        include=["reasoning.encrypted_content"],
        stream=False,
      )
      observation.usage = response.usage
      observation.finish_reasons = (self._finish_reason(response),)
      return response
