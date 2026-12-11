"""Alibaba Model Studio chat dialect, including native multimodal parts."""

from collections.abc import Sequence
import json
import typing
import time

from openai import AsyncStream
from openai.types.chat import ChatCompletionChunk
from opentelemetry import trace
from opentelemetry.trace import INVALID_SPAN
import pydantic

from inkcre_core.schemas.ai import (
  AICapabilityType,
  AudioContentPart,
  AssistantMessage,
  FunctionTool,
  ImageContentPart,
  Message,
  OCRResult,
  SystemMessage,
  TextContentPart,
  ToolCall,
  ToolChoice,
  TranscriptionResult,
  UserMessage,
  VideoContentPart,
)

from inkcre_core.libs.obsrv.telemetry import is_enabled

from ..contracts import AIOutputContractError
from ..main import AIManager
from ..telemetry import record_response_usage
from .openai_compatible import OpenAICompatibleConfig, OpenAICompatibleDialect


_OMNI_NO_VISIBLE_TEXT = "[NO_VISIBLE_TEXT]"
_OMNI_OCR_INSTRUCTION = (
  "Read the text actually visible in this image. Copy only legible characters "
  "verbatim, in reading order, preserving line breaks. Omit guesses and descriptions. "
  f"If you cannot read any text, respond with exactly {_OMNI_NO_VISIBLE_TEXT}."
)


def _is_qwen_omni(model: str) -> bool:
  return model.startswith("qwen") and "-omni-" in model


@AIManager.register_dialect(
  "core.alibaba-model-studio.v1",
  description="Alibaba Model Studio OpenAI-compatible multimodal chat protocol.",
  config_model=OpenAICompatibleConfig,
)
class AlibabaModelStudioDialect(OpenAICompatibleDialect):
  """Translate canonical chat through Model Studio's multimodal extensions."""

  supported_features: dict[AICapabilityType, frozenset[str]] = {
    "chat": frozenset({"tool_calling"}),
  }
  supported_input_modalities: dict[AICapabilityType, frozenset[str]] = {
    **OpenAICompatibleDialect.supported_input_modalities,
    "chat": frozenset({"text", "image", "audio", "video"}),
  }

  @classmethod
  def _user_content_params(cls, message: UserMessage) -> list[dict[str, typing.Any]]:
    result: list[dict[str, typing.Any]] = []
    for part in message.content:
      if isinstance(part, TextContentPart):
        result.append({"type": "text", "text": part.text})
      elif isinstance(part, ImageContentPart):
        result.append(
          {
            "type": "image_url",
            "image_url": {
              "url": cls._url_or_inline_data(
                mime_type=part.mime_type,
                data=part.data,
                transfer_url=part.transfer_url,
              )
            },
          }
        )
      elif isinstance(part, AudioContentPart):
        subtype = part.mime_type.removeprefix("audio/")
        result.append(
          {
            "type": "input_audio",
            "input_audio": {
              "data": cls._url_or_inline_data(
                mime_type=part.mime_type,
                data=part.data,
                transfer_url=part.transfer_url,
              ),
              "format": {"mpeg": "mp3", "x-wav": "wav"}.get(subtype, subtype),
            },
          }
        )
      elif isinstance(part, VideoContentPart):
        result.append(
          {
            "type": "video_url",
            "video_url": {
              "url": cls._url_or_inline_data(
                mime_type=part.mime_type,
                data=part.data,
                transfer_url=part.transfer_url,
              )
            },
          }
        )
    return result

  async def chat(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    messages: Sequence[Message],
    tools: Sequence[FunctionTool],
    tool_choice: ToolChoice | None,
  ) -> AssistantMessage:
    arguments: dict[str, typing.Any] = {
      "model": native_model_id,
      "messages": self._message_params(messages),
    }
    if _is_qwen_omni(native_model_id):
      arguments["modalities"] = ["text"]
    if tools:
      arguments["tools"] = self._tool_params(tools)
    if tool_choice is not None:
      arguments["tool_choice"] = self._tool_choice_param(tool_choice)

    text, calls = await self._stream_chat(config, arguments, operation_name="chat")
    parsed_calls: list[ToolCall] = []
    for index in sorted(calls):
      call = calls[index]
      if not call["id"] or not call["name"]:
        raise AIOutputContractError("Alibaba chat stream returned an incomplete ToolCall")
      try:
        arguments_object = json.loads(call["arguments"])
      except json.JSONDecodeError as error:
        raise AIOutputContractError(
          f"ToolCall {call['id']!r} arguments are not valid JSON"
        ) from error
      if not isinstance(arguments_object, dict):
        raise AIOutputContractError(
          f"ToolCall {call['id']!r} arguments must be a JSON object"
        )
      parsed_calls.append(
        ToolCall(id=call["id"], tool=call["name"], arguments=arguments_object)
      )
    content = text or None
    if content is None and not parsed_calls:
      raise AIOutputContractError("Alibaba chat stream returned no content or ToolCalls")
    return AssistantMessage(content=content, tool_calls=tuple(parsed_calls))

  async def _stream_chat(
    self,
    config: pydantic.BaseModel,
    arguments: dict[str, typing.Any],
    *,
    operation_name: str,
  ) -> tuple[str, dict[int, dict[str, str]]]:
    client = self._client_factory(self._config(config))
    span = trace.get_current_span() if is_enabled() else INVALID_SPAN
    span.set_attribute("gen_ai.request.stream", True)
    started = time.monotonic()
    usage = None
    finish_reasons: list[str] = []
    first_chunk = True
    try:
      stream = typing.cast(
        AsyncStream[ChatCompletionChunk],
        await client.chat.completions.create(
          stream=True, stream_options={"include_usage": True}, **arguments
        ),
      )
      text_parts: list[str] = []
      calls: dict[int, dict[str, str]] = {}
      async for chunk in stream:
        if first_chunk:
          span.set_attribute(
            "gen_ai.response.time_to_first_chunk", time.monotonic() - started
          )
          first_chunk = False
        # Usage-only terminal chunks have no choices. Totals replace earlier totals.
        if chunk.usage is not None:
          usage = chunk.usage
        if not chunk.choices:
          continue
        if chunk.choices[0].finish_reason is not None:
          finish_reasons = [chunk.choices[0].finish_reason]
        delta = chunk.choices[0].delta
        if isinstance(delta.content, str):
          text_parts.append(delta.content)
        for call in delta.tool_calls or ():
          current = calls.setdefault(call.index, {"id": "", "name": "", "arguments": ""})
          if call.id:
            current["id"] = call.id
          if call.function is not None:
            if call.function.name:
              current["name"] += call.function.name
            if call.function.arguments:
              current["arguments"] += call.function.arguments
    finally:
      record_response_usage(operation_name, usage, finish_reasons)
      await client.close()
    return "".join(text_parts), calls

  async def transcribe(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    audio: AudioContentPart,
    *,
    language: str | None = None,
    prompt: str | None = None,
  ) -> TranscriptionResult:
    messages: list[Message] = []
    arguments: dict[str, typing.Any] = {"model": native_model_id}
    if _is_qwen_omni(native_model_id):
      instruction = (
        "Transcribe all spoken words verbatim in their original language. "
        "Return only the transcript, or empty text if no speech is audible."
      )
      if language:
        instruction += f" The expected speech language is {language}."
      if prompt:
        instruction += f" Transcription context: {prompt}"
      messages.append(SystemMessage(content=instruction))
      arguments["modalities"] = ["text"]
    else:
      if prompt is not None:
        messages.append(SystemMessage(content=prompt))
      asr_options: dict[str, str | bool] = {"enable_itn": True}
      if language is not None:
        asr_options["language"] = language
      arguments["extra_body"] = {"asr_options": asr_options}
    messages.append(UserMessage(content=(audio,)))
    arguments["messages"] = self._message_params(messages)
    text, _ = await self._stream_chat(
      config,
      arguments,
      operation_name="transcription",
    )
    return TranscriptionResult(text=text.strip())

  async def ocr(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    image: ImageContentPart,
    *,
    prompt: str | None = None,
  ) -> OCRResult:
    arguments: dict[str, typing.Any] = {"model": native_model_id}
    is_omni = _is_qwen_omni(native_model_id)
    if is_omni:
      instruction = prompt or _OMNI_OCR_INSTRUCTION
      messages: Sequence[Message] = (
        UserMessage(content=(image, TextContentPart(text=instruction))),
      )
      arguments["modalities"] = ["text"]
    else:
      messages = self._ocr_messages(image, prompt)
    arguments["messages"] = self._message_params(messages)
    text, _ = await self._stream_chat(
      config,
      arguments,
      operation_name="ocr",
    )
    text = text.strip()
    if is_omni and not prompt and text.strip(" \t\r\n[]`\"'.").upper() == "NO_VISIBLE_TEXT":
      text = ""
    return OCRResult(text=text)
