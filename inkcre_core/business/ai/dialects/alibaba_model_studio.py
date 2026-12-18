import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Unpack

import pydantic
from opentelemetry import trace
from opentelemetry.trace import INVALID_SPAN

from inkcre_core.libs.obsrv.telemetry import is_enabled
from inkcre_core.schemas.ai import (
  AICapabilityType,
  AssistantMessage,
  AudioContentPart,
  FunctionTool,
  ImageContentPart,
  JSONValue,
  Message,
  OCRResult,
  SystemMessage,
  TextContentPart,
  ToolCall,
  ToolChoice,
  TranscriptionResult,
  UserContentPart,
  UserMessage,
)

from ..contracts import AIOutputContractError
from ..main import AIManager
from ..telemetry import record_response_usage
from .openai_compatible import (
  _ToolOptions,
  OpenAICompatibleConfig,
  OpenAICompatibleDialect,
  parse_tool_call,
)


@dataclass
class _StreamCall:
  id: str = ""
  name: str = ""
  arguments: str = ""


class _StreamOptions(_ToolOptions, total=False):
  modalities: list[Literal["text", "audio"]]
  extra_body: object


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

  supported_features = {"chat": frozenset({"tool_calling"})}
  supported_input_modalities: dict[AICapabilityType, frozenset[str]] = {
    "embedding": frozenset({"text"}),
    "chat": frozenset({"text", "image", "audio", "video"}),
    "transcription": frozenset({"audio"}),
    "ocr": frozenset({"image"}),
  }

  @classmethod
  def _content_part(cls, part: UserContentPart) -> dict[str, JSONValue]:
    if part.type == "video":
      return {"type": "video_url", "video_url": {"url": cls._url_or_inline_data(part)}}
    if part.type == "audio":
      subtype = part.mime_type.removeprefix("audio/")
      return {
        "type": "input_audio",
        "input_audio": {
          "data": cls._url_or_inline_data(part),
          "format": {"mpeg": "mp3", "x-wav": "wav"}.get(subtype, subtype),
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
    text, calls = await self._stream_chat(
      config,
      native_model_id,
      messages,
      operation_name="chat",
      modalities=["text"],
      **self._tool_options(tools, tool_choice),
    )
    parsed_calls: list[ToolCall] = []
    for index in sorted(calls):
      call = calls[index]
      if not call.id or not call.name:
        raise AIOutputContractError("Alibaba chat stream returned an incomplete ToolCall")
      parsed_calls.append(parse_tool_call(call.id, call.name, call.arguments))
    content = text or None
    if content is None and not parsed_calls:
      raise AIOutputContractError("Alibaba chat stream returned no content or ToolCalls")
    return AssistantMessage(content=content, tool_calls=tuple(parsed_calls))

  async def _stream_chat(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    messages: Sequence[Message],
    *,
    operation_name: str,
    **options: Unpack[_StreamOptions],
  ) -> tuple[str, dict[int, _StreamCall]]:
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
        **options,
      )
      text_parts: list[str] = []
      calls: dict[int, _StreamCall] = {}
      active_slots: dict[int, int] = {}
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
          raw_index = call.index
          slot = active_slots.get(raw_index, raw_index)
          if call.id and slot in calls and calls[slot].id and calls[slot].id != call.id:
            slot = max(calls) + 1
          active_slots[raw_index] = slot
          current = calls.setdefault(slot, _StreamCall())
          current.id = call.id or current.id
          if call.function is not None:
            current.name += call.function.name or ""
            current.arguments += call.function.arguments or ""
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
    is_omni = _is_qwen_omni(native_model_id)
    options: _StreamOptions = {}
    if is_omni:
      instruction = (
        "Transcribe all spoken words verbatim in their original language. "
        "Return only the transcript, or empty text if no speech is audible."
      )
      if language:
        instruction += f" The expected speech language is {language}."
      if prompt:
        instruction += f" Transcription context: {prompt}"
      messages.append(SystemMessage(content=instruction))
      options["modalities"] = ["text"]
    else:
      if prompt is not None:
        messages.append(SystemMessage(content=prompt))
      asr_options: dict[str, JSONValue] = {"enable_itn": True}
      if language is not None:
        asr_options["language"] = language
      options["extra_body"] = {"asr_options": asr_options}
    messages.append(UserMessage(content=(audio,)))
    text, _ = await self._stream_chat(
      config,
      native_model_id,
      messages,
      operation_name="transcription",
      **options,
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
    is_omni = _is_qwen_omni(native_model_id)
    options: _StreamOptions = {}
    if is_omni:
      instruction = prompt or _OMNI_OCR_INSTRUCTION
      messages: Sequence[Message] = (
        UserMessage(content=(image, TextContentPart(text=instruction))),
      )
      options["modalities"] = ["text"]
    else:
      messages = self._ocr_messages(image, prompt)
    text, _ = await self._stream_chat(
      config,
      native_model_id,
      messages,
      operation_name="ocr",
      **options,
    )
    text = text.strip()
    if is_omni and not prompt and text.strip(" \t\r\n[]`\"'.").upper() == "NO_VISIBLE_TEXT":
      text = ""
    return OCRResult(text=text)
