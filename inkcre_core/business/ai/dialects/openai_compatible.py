import base64
import json
import typing
from collections.abc import Callable, Sequence

import pydantic
from openai import AsyncOpenAI
from openai.types.chat import (
  ChatCompletionAssistantMessageParam,
  ChatCompletionMessage,
  ChatCompletionMessageParam,
  ChatCompletionToolChoiceOptionParam,
  ChatCompletionToolParam,
)

from inkcre_core.schemas.ai import (
  AssistantMessage,
  AudioContentPart,
  FunctionTool,
  ImageContentPart,
  JSONValue,
  Message,
  NamedToolChoice,
  ToolCall,
  ToolChoice,
  UserContentPart,
  VideoContentPart,
)
from inkcre_core.schemas.info_base.main import Vector

from ..contracts import AIDialectAdapter, AIInputUnavailableError, AIOutputContractError
from ..main import AIManager
from ..telemetry import record_response_usage

INLINE_MEDIA_MAX_BYTES = 7 * 1024 * 1024


class _ToolOptions(typing.TypedDict, total=False):
  tools: list[ChatCompletionToolParam]
  tool_choice: ChatCompletionToolChoiceOptionParam


def parse_tool_call(call_id: str, name: str, arguments: str) -> ToolCall:
  try:
    parsed = json.loads(arguments)
  except (TypeError, json.JSONDecodeError) as error:
    raise AIOutputContractError(
      f"ToolCall {call_id!r} arguments are not valid JSON"
    ) from error
  if not isinstance(parsed, dict):
    raise AIOutputContractError(f"ToolCall {call_id!r} arguments must be a JSON object")
  return ToolCall(id=call_id, tool=name, arguments=parsed)


class OpenAICompatibleConfig(pydantic.BaseModel):
  """Connection values for one OpenAI-compatible provider instance."""

  model_config = pydantic.ConfigDict(extra="forbid")

  api_key: pydantic.SecretStr
  base_url: str | None = pydantic.Field(default=None, min_length=1)


OpenAIClientFactory: typing.TypeAlias = Callable[[OpenAICompatibleConfig], AsyncOpenAI]


@AIManager.register_dialect(
  "core.openai-compatible.v1",
  description="OpenAI-compatible embedding and chat protocol.",
  config_model=OpenAICompatibleConfig,
)
class OpenAICompatibleDialect(AIDialectAdapter):
  """Translate canonical AI contracts through the OpenAI Python SDK."""

  supported_features = {"chat": frozenset({"tool_calling"})}
  supported_input_modalities = {
    "embedding": frozenset({"text"}),
    "chat": frozenset({"text", "image", "audio"}),
  }

  def __init__(self, client_factory: OpenAIClientFactory | None = None) -> None:
    self._client_factory = client_factory or self._create_client

  @staticmethod
  def _create_client(config: OpenAICompatibleConfig) -> AsyncOpenAI:
    return AsyncOpenAI(
      api_key=config.api_key.get_secret_value(),
      base_url=config.base_url,
    )

  @staticmethod
  def _config(config: pydantic.BaseModel) -> OpenAICompatibleConfig:
    return typing.cast(OpenAICompatibleConfig, config)

  async def embed(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    inputs: Sequence[str],
    dimensions: int,
  ) -> tuple[Vector, ...]:
    client = self._client_factory(self._config(config))
    usage = None
    try:
      response = await client.embeddings.create(
        model=native_model_id,
        input=tuple(inputs),
        dimensions=dimensions,
        encoding_format="float",
      )
      usage = getattr(response, "usage", None)
    finally:
      record_response_usage("embeddings", usage)
      await client.close()

    by_index = {item.index: tuple(item.embedding) for item in response.data}
    expected = set(range(len(inputs)))
    if set(by_index) != expected:
      raise AIOutputContractError(
        "OpenAI-compatible embedding response indices do not cover the input batch"
      )
    return tuple(by_index[index] for index in range(len(inputs)))

  @staticmethod
  def _url_or_inline_data(
    part: ImageContentPart | AudioContentPart | VideoContentPart,
  ) -> str:
    if len(part.data) <= INLINE_MEDIA_MAX_BYTES:
      return f"data:{part.mime_type};base64,{base64.b64encode(part.data).decode('ascii')}"
    if part.transfer_url is not None:
      return part.transfer_url
    raise AIInputUnavailableError(
      "Media exceeds the inline transfer bound and has no transfer URL"
    )

  @staticmethod
  def _audio_format(mime_type: str) -> str:
    formats = {
      "audio/mpeg": "mp3",
      "audio/mp3": "mp3",
      "audio/wav": "wav",
      "audio/x-wav": "wav",
    }
    try:
      return formats[mime_type]
    except KeyError as error:
      raise AIInputUnavailableError(
        f"OpenAI Chat input_audio does not support {mime_type!r}"
      ) from error

  @classmethod
  def _content_part(cls, part: UserContentPart) -> dict[str, JSONValue]:
    if part.type == "text":
      return {"type": "text", "text": part.text}
    if part.type == "image":
      return {"type": "image_url", "image_url": {"url": cls._url_or_inline_data(part)}}
    if part.type == "video":
      raise AIInputUnavailableError(
        "OpenAI Chat does not define a canonical video input part"
      )
    if len(part.data) > INLINE_MEDIA_MAX_BYTES:
      raise AIInputUnavailableError(
        "OpenAI Chat input_audio cannot use a transfer URL and exceeds the "
        "inline transfer bound"
      )
    return {
      "type": "input_audio",
      "input_audio": {
        "data": base64.b64encode(part.data).decode("ascii"),
        "format": cls._audio_format(part.mime_type),
      },
    }

  @classmethod
  def _message_params(cls, messages: Sequence[Message]) -> list[ChatCompletionMessageParam]:
    result: list[ChatCompletionMessageParam] = []
    for message in messages:
      if message.type == "system":
        result.append({"role": "system", "content": message.content})
      elif message.type == "user":
        result.append(
          typing.cast(
            ChatCompletionMessageParam,
            {
              "role": "user",
              "content": [cls._content_part(part) for part in message.content],
            },
          )
        )
      elif message.type == "assistant":
        assistant: ChatCompletionAssistantMessageParam = {
          "role": "assistant",
          "content": message.content,
        }
        if message.tool_calls:
          assistant["tool_calls"] = [
            {
              "id": call.id,
              "type": "function",
              "function": {
                "name": call.tool,
                "arguments": json.dumps(
                  call.arguments,
                  separators=(",", ":"),
                  sort_keys=True,
                ),
              },
            }
            for call in message.tool_calls
          ]
        result.append(assistant)
      elif message.type == "tool_result":
        result.extend(
          {
            "role": "tool",
            "tool_call_id": tool_result.tool_call_id,
            "content": json.dumps(
              {
                "content": tool_result.content,
                "is_error": tool_result.is_error,
              },
              separators=(",", ":"),
              sort_keys=True,
            ),
          }
          for tool_result in message.results
        )
      else:
        typing.assert_never(message)
    return result

  @staticmethod
  def _tool_options(
    tools: Sequence[FunctionTool], choice: ToolChoice | None
  ) -> _ToolOptions:
    options: _ToolOptions = {}
    if tools:
      options["tools"] = [
        {
          "type": "function",
          "function": {
            "name": tool.id,
            "description": tool.description,
            "parameters": dict(tool.input_schema),
          },
        }
        for tool in tools
      ]
    if choice is not None:
      options["tool_choice"] = (
        {"type": "function", "function": {"name": choice.tool}}
        if isinstance(choice, NamedToolChoice)
        else choice
      )
    return options

  def supports_tool_choice(self, tool_choice: ToolChoice) -> bool:
    return isinstance(tool_choice, NamedToolChoice) or tool_choice in {
      "none",
      "auto",
      "required",
    }

  @staticmethod
  def _assistant_message(message: ChatCompletionMessage) -> AssistantMessage:
    calls: list[ToolCall] = []
    for call in message.tool_calls or ():
      if call.type != "function":
        raise AIOutputContractError(
          f"Unsupported OpenAI-compatible ToolCall type: {call.type!r}"
        )
      calls.append(parse_tool_call(call.id, call.function.name, call.function.arguments))
    return AssistantMessage(content=message.content, tool_calls=tuple(calls))

  async def chat(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    messages: Sequence[Message],
    tools: Sequence[FunctionTool],
    tool_choice: ToolChoice | None,
  ) -> AssistantMessage:
    client = self._client_factory(self._config(config))
    usage = None
    finish_reasons: list[str] = []
    try:
      response = await client.chat.completions.create(
        model=native_model_id,
        messages=self._message_params(messages),
        stream=False,
        **self._tool_options(tools, tool_choice),
      )
      usage = response.usage
      finish_reasons = [choice.finish_reason for choice in response.choices]
    finally:
      record_response_usage("chat", usage, finish_reasons)
      await client.close()

    if not response.choices:
      raise AIOutputContractError("OpenAI-compatible chat response has no choices")
    return self._assistant_message(response.choices[0].message)
