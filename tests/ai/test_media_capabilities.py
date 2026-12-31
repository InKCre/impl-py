"""Offline tests of model eligibility, request encoding and provider output."""

import asyncio
from dataclasses import replace
import json
from typing import cast
from unittest.mock import AsyncMock, Mock

import httpx
import openai
import pydantic
import pytest

from app.schemas.ai import OCRResult as LegacyOCRResult
from inkcre_core.business import ai
from inkcre_core.business.agent import (
  READ_TOOL_OUTPUT_TOOL,
  AgentManager,
  AgentRuntimeConfig,
  ToolOutputTruncationConfig,
)
from inkcre_core.business.ai import AIManager, AlibabaModelStudioDialect, requirements
from inkcre_core.business.ai.dialects import openai_compatible
from inkcre_core.libs.obsrv import telemetry
from inkcre_core.persistence.agent.repository import AgentRepository
from inkcre_core.persistence.ai.repository import AIRepository
from inkcre_core.schemas import ai as schema
from inkcre_core.schemas.agent import AgentDefinitionModel

OPENAI = "core.openai-compatible.v1"
ALIBABA = "core.alibaba-model-studio.v1"
AUDIO = schema.AudioContentPart(data=b"sound", mime_type="audio/mpeg")
IMAGE = schema.ImageContentPart(data=b"pixels", mime_type="image/jpeg")
ASR = schema.TranscriptionCapability(
  input_modalities=("audio",), output_modalities=("text",), features=("timestamps",)
)
OCR = schema.OCRCapability(input_modalities=("image",), output_modalities=("text",))
CONFIG = ai.OpenAICompatibleConfig(api_key=pydantic.SecretStr("test-key"))


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch):
  # The test owns its adapters. Never restore bound methods onto a shared instance.
  monkeypatch.setattr(AIManager, "_DIALECTS", {})
  AIManager.register_dialect("core.openai-responses.v1")(ai.OpenAIResponsesDialect)
  AIManager.register_dialect(OPENAI)(ai.OpenAICompatibleDialect)
  AIManager.register_dialect(ALIBABA)(AlibabaModelStudioDialect)
  models = {
    41: schema.AIModelModel(
      id=41, provider=7, native_model_id="exact-asr", capabilities=(ASR,)
    ),
    42: schema.AIModelModel(
      id=42, provider=7, native_model_id="exact-ocr", capabilities=(OCR,)
    ),
  }
  providers = {
    7: schema.AIProviderModel(
      id=7,
      name="provider",
      dialect=OPENAI,
      config={"api_key": "test-key", "base_url": "http://127.0.0.1:1/v1"},
    )
  }

  async def records(_repository, model_id: int):
    model = models.get(model_id)
    return model, providers.get(model.provider) if model else None

  monkeypatch.setattr(AIRepository, "execution_records", records)
  return models, providers


def test_canonical_capabilities_and_segment_validation():
  assert LegacyOCRResult is schema.OCRResult
  assert schema.normalize_capabilities((ASR.model_dump(), OCR.model_dump())) == (OCR, ASR)
  with pytest.raises(pydantic.ValidationError, match="duplicate"):
    schema.AIModelModel.model_validate(
      {"provider": 7, "native_model_id": "duplicate", "capabilities": (ASR, ASR)}
    )
  for start, end in ((-1, 0), (1, 0), (0, -1)):
    with pytest.raises(pydantic.ValidationError):
      schema.TranscriptionSegment(start_ms=start, end_ms=end, text="words")
  segment = schema.TranscriptionSegment(start_ms=0, end_ms=0, text="words")
  with pytest.raises(pydantic.ValidationError, match="frozen"):
    setattr(segment, "text", "other")


@pytest.mark.parametrize("target", [41, 42])
async def test_manager_rejects_unavailable_exact_target(monkeypatch, catalog, wire, target):
  requirement = requirements.TRANSCRIPTION if target == 41 else requirements.OCR

  async def execute(identity: int):
    if target == 41:
      return await AIManager.transcribe(identity, AUDIO)
    return await AIManager.ocr(identity, IMAGE)

  models, providers = catalog
  record, provider = models[target], providers[7]
  (declared,) = record.capabilities
  no_input = declared.model_copy(update={"input_modalities": ("text",)})
  no_output = declared.model_copy(update={"output_modalities": ("image",)})
  adapter = AIManager._registration(OPENAI).adapter
  assert not await AIManager.can_execute(999, requirement)
  with pytest.raises(ai.AIModelNotFoundError):
    await execute(999)
  for obj, field, value, error in (
    (record, "enabled", False, ai.AIModelDisabledError),
    (record, "provider", 999, ai.AIProviderNotFoundError),
    (record, "capabilities", (), ai.AICapabilityUnavailableError),
    (record, "capabilities", (no_input,), ai.AICapabilityUnavailableError),
    (record, "capabilities", (no_output,), ai.AICapabilityUnavailableError),
    (provider, "enabled", False, ai.AIProviderDisabledError),
    (provider, "dialect", "test.unregistered.v1", ai.UnknownAIDialectError),
    (provider, "config", {}, ai.InvalidAIProviderConfigError),
    (adapter, "supported_input_modalities", {}, ai.AIInputUnavailableError),
  ):
    with monkeypatch.context() as change:
      change.setattr(obj, field, value)
      assert not await AIManager.can_execute(target, requirement)
      with pytest.raises(error):
        await execute(target)
  assert not wire.clients


async def test_media_type_required_and_alibaba_has_no_timestamps(catalog):
  _, providers = catalog
  providers[7].dialect = ALIBABA
  requirement = requirements.TRANSCRIPTION
  assert await AIManager.can_execute(41, requirement)
  assert not await AIManager.can_execute(
    41, replace(requirement, features=frozenset({"timestamps"}))
  )
  with pytest.raises(ai.AIInputUnavailableError, match="AudioContentPart"):
    await AIManager.transcribe(41, cast(schema.AudioContentPart, IMAGE))
  with pytest.raises(ai.AIInputUnavailableError, match="ImageContentPart"):
    await AIManager.ocr(42, cast(schema.ImageContentPart, AUDIO))


async def test_chat_checks_the_whole_history_and_effective_tools(catalog, monkeypatch):
  models, _ = catalog
  chat = schema.ChatCapability(input_modalities=("text",), output_modalities=("text",))
  models[41].capabilities = (chat,)
  agent = AgentDefinitionModel(
    name="reader", system_prompt="sys", model=41, tools=(), max_model_calls_per_turn=1
  )

  async def inputs(_repository, _agent_id):
    return agent, models[agent.model].capabilities

  monkeypatch.setattr(AgentRepository, "get", AsyncMock(return_value=agent))
  monkeypatch.setattr(AgentRepository, "thread_inputs", inputs)
  send = AsyncMock(return_value=schema.AssistantMessage(content="done"))
  monkeypatch.setattr(AIManager._registration(OPENAI).adapter, "chat", send)
  text = schema.UserMessage.from_text("question")
  history = (
    schema.UserMessage(content=(IMAGE,)),
    schema.AssistantMessage(content="seen"),
    text,
  )
  assert await AgentManager.can_execute(1, "text")
  assert not await AgentManager.can_execute(1, "image")
  with pytest.raises(ai.AICapabilityUnavailableError):
    await AIManager.chat(41, history)

  async def run(runtime: AgentRuntimeConfig):
    thread = await AgentManager.create_thread(1, runtime=runtime)
    await thread.start_turn(text)

  reader = AgentRuntimeConfig(truncation=ToolOutputTruncationConfig(expose_reader="always"))
  with pytest.raises(ai.AIFeatureUnavailableError):
    await run(reader)
  agent.tool_choice = "auto"
  assert not await AgentManager.can_execute(1, "text")
  models[41].capabilities = (chat.model_copy(update={"features": ("tool_calling",)}),)
  assert await AgentManager.can_execute(1, "text")
  with pytest.raises(ValueError, match="requires at least one Tool"):
    await run(AgentRuntimeConfig())
  send.assert_not_awaited()
  await run(reader)
  (call,) = send.await_args_list
  assert [tool.id for tool in call.args[3]] == [READ_TOOL_OUTPUT_TOOL]


async def test_embedding_with_legacy_adapter(catalog, monkeypatch, wire):
  models, _ = catalog
  models[41].capabilities = (
    schema.EmbeddingCapability(input_modalities=("text",), output_modalities=("vector",)),
  )
  adapter = AIManager._registration(OPENAI).adapter
  monkeypatch.setattr(adapter, "supported_input_modalities", {})
  assert not await AIManager.can_execute(41, requirements.EMBEDDING)

  payload = {"data": [{"index": 0, "embedding": [0.5]}], "usage": {"prompt_tokens": 4}}
  wire.respond(httpx.Response(200, json=payload))
  usage = Mock(side_effect=RuntimeError("observation unavailable"))
  monkeypatch.setattr(telemetry, "record_event", usage)
  assert await AIManager.embed(41, ("text",), 1) == ((0.5,),)
  usage.assert_any_call("ai.usage", {"inkcre.operation": "embeddings", "input_tokens": 4})

  for vector, reason in (((1.0, 0.0), "dimension"), ((0.0,), "non-zero")):
    monkeypatch.setattr(adapter, "embed", AsyncMock(return_value=(vector,)))
    with pytest.raises(ai.AIOutputContractError, match=reason):
      await AIManager.embed(41, ("text",), 1)


@pytest.mark.parametrize("responses", [False, True], ids=["mp3", "responses-wav"])
async def test_transcription_uses_selected_model_and_preserves_segments(
  catalog, wire, monkeypatch, responses
):
  _, providers = catalog
  if responses:
    providers[7].dialect = "core.openai-responses.v1"
    providers[7].config = {**providers[7].config, "reasoning_effort": "high"}
  audio = (
    schema.AudioContentPart(data=b"RIFFdata", mime_type="audio/wav") if responses else AUDIO
  )
  request = replace(requirements.TRANSCRIPTION, features=frozenset({"timestamps"}))
  events = Mock()
  monkeypatch.setattr(telemetry, "record_event", events)
  assert await AIManager.can_execute(41, request)
  events.assert_not_called()
  assert not wire.clients
  report = Mock(wraps=openai_compatible.record_response_usage)
  monkeypatch.setattr(openai_compatible, "record_response_usage", report)
  reply: dict[str, object] = {
    "text": " speech ",
    "language": "english",
    "segments": [{"start": 0.1236, "end": 2.5, "text": " speech"}],
  }
  if not responses:
    reply["usage"] = {"type": "duration", "seconds": 3}
  wire.respond(httpx.Response(200, json=reply))
  assert await AIManager.transcribe(
    41, audio, language="en", prompt="Names"
  ) == schema.TranscriptionResult(
    text=" speech ",
    language="english",
    segments=(schema.TranscriptionSegment(start_ms=124, end_ms=2500, text=" speech"),),
  )
  (sent,) = wire.requests
  assert sent.method == "POST" and sent.url.path == "/v1/audio/transcriptions"
  assert sent.headers["content-type"].startswith("multipart/form-data;")
  suffix = "wav" if responses else "mp3"
  for part in (
    f'name="file"; filename="audio.{suffix}"'.encode(),
    f"Content-Type: {audio.mime_type}".encode(),
    audio.data,
    b"exact-asr",
    b"verbose_json",
    b'name="language"\r\n\r\nen',
    b'name="prompt"\r\n\r\nNames',
  ):
    assert part in sent.content
  assert b"reasoning" not in sent.content
  if responses:
    report.assert_called_once_with("transcription", None, ())
  else:
    assert report.call_args.args[1].seconds == 3
  events.assert_any_call("ai.usage", {"inkcre.operation": "transcription"})


@pytest.mark.parametrize(
  ("response", "error"),
  [
    (httpx.Response(200, text="speech"), None),
    (httpx.Response(200, json={"text": "speech"}), None),
    (
      httpx.Response(
        200, json={"text": "speech", "segments": [{"start": 3, "end": 2, "text": "wrong"}]}
      ),
      ai.AIOutputContractError,
    ),
    (httpx.Response(400, json={"error": "failed"}), openai.BadRequestError),
  ],
  ids=["text", "json", "invalid-time", "http-error"],
)
async def test_openai_transcription_response_variants(catalog, wire, response, error):
  wire.respond(response)
  if error:
    with pytest.raises(error):
      await AIManager.transcribe(41, AUDIO)
  else:
    assert await AIManager.transcribe(41, AUDIO) == schema.TranscriptionResult(
      text="speech"
    )
  assert b'name="language"' not in wire.requests[0].content
  assert b'name="prompt"' not in wire.requests[0].content


@pytest.mark.parametrize(
  ("prompt", "response"), [(None, " visible \n"), ("Read labels", None)]
)
async def test_openai_ocr_vision_wire_and_empty_result(
  monkeypatch, catalog, wire, prompt, response
):
  events = Mock()
  monkeypatch.setattr(telemetry, "record_event", events)
  assert await AIManager.can_execute(42, requirements.OCR)
  events.assert_not_called()
  wire.respond(
    httpx.Response(
      200,
      json={
        "id": "completion",
        "model": "exact-ocr",
        "object": "chat.completion",
        "created": 1,
        "choices": [
          {
            "index": 0,
            "message": {"role": "assistant", "content": response},
            "finish_reason": "stop",
          }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
      },
    )
  )
  assert (await AIManager.ocr(42, IMAGE, prompt=prompt)).text == (response or "").strip()
  (body,) = wire.bodies("chat/completions")
  assert body["model"] == "exact-ocr" and body["stream"] is False
  instruction, image = body["messages"]
  assert instruction["role"] == "system"
  if prompt:
    assert instruction["content"] == prompt
  else:
    assert (
      "visible text verbatim" in instruction["content"]
      and "without commentary" in instruction["content"]
    )
  assert image == {
    "role": "user",
    "content": [
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,cGl4ZWxz"}}
    ],
  }
  events.assert_any_call(
    "ai.usage", {"inkcre.operation": "ocr", "input_tokens": 3, "output_tokens": 1}
  )


def _data(*chunks: object) -> str:
  return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)


def _events(*chunks: object) -> httpx.Response:
  return httpx.Response(
    200,
    text=_data(*chunks) + "data: [DONE]\n\n",
    headers={"content-type": "text/event-stream"},
  )


def _text(content: str) -> tuple[dict[str, pydantic.JsonValue], ...]:
  return (
    {"choices": [{"index": 0, "delta": {"content": content}}]},
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    {
      "choices": [],
      "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
    },
  )


@pytest.mark.parametrize("interrupted", [False, True])
async def test_stream_reports_last_known_usage_once_and_closes(
  wire, monkeypatch, interrupted
):
  async def stream():
    yield b'data: {"choices": [], "usage": {"prompt_tokens": 3}}\n\n'
    yield _data(*_text("text")).encode()
    if interrupted:
      raise asyncio.CancelledError
    yield b"data: [DONE]\n\n"

  wire.respond(
    httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})
  )
  events = Mock()
  monkeypatch.setattr(telemetry, "record_event", events)
  request = AlibabaModelStudioDialect().ocr(CONFIG, "qwen", IMAGE)
  if interrupted:
    with pytest.raises(asyncio.CancelledError):
      await request
  else:
    assert (await request).text == "text"
  events.assert_called_once_with(
    "ai.usage", {"inkcre.operation": "ocr", "input_tokens": 8, "output_tokens": 2}
  )


def _tool_delta(index: int, call_id: str | None, name: str | None, arguments: str):
  call = {
    "index": index,
    "type": "function",
    "id": call_id,
    "function": {"name": name, "arguments": arguments},
  }
  return {"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]}


@pytest.mark.parametrize("model", ["qwen-plus", "qwen3.5-omni-flash"])
async def test_alibaba_chat_requests_text_modalities(wire, model):
  tool = schema.FunctionTool(
    id="record_video_organization", description="Record", input_schema={}
  )

  wire.respond(
    _events(
      _tool_delta(0, "first", tool.id, '{"video_block_id":'),
      _tool_delta(0, None, None, "42}"),
      _tool_delta(0, "second", "submit_graph", "{}"),
      # A reused index must not reserve the next real index, even if its ID arrives late.
      _tool_delta(1, None, "review", '{"item":'),
      _tool_delta(1, "third", None, "31}"),
      {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    )
  )
  dialect = AlibabaModelStudioDialect()
  message = schema.UserMessage.from_text("Record video 42.")
  result = await dialect.chat(CONFIG, model, (message,), (tool,), None)
  (body,) = wire.bodies("chat/completions")
  assert body["modalities"] == ["text"]
  assert body["tools"][0]["function"]["name"] == tool.id
  assert result.tool_calls == (
    schema.ToolCall(id="first", tool=tool.id, arguments={"video_block_id": 42}),
    schema.ToolCall(id="second", tool="submit_graph", arguments={}),
    schema.ToolCall(id="third", tool="review", arguments={"item": 31}),
  )


async def test_alibaba_unidentified_fragment_cannot_complete_another_tool_call(wire):
  stream = _events(
    _tool_delta(0, "first", "resolver", "{}"),
    _tool_delta(0, "second", "record", '{"item":'),
    _tool_delta(1, None, None, "31}"),
  )
  wire.respond(stream)
  message = schema.UserMessage.from_text("hi")
  with pytest.raises(ai.AIOutputContractError):
    await AlibabaModelStudioDialect().chat(
      CONFIG, "qwen3.5-omni-flash", (message,), (), None
    )


@pytest.mark.parametrize(
  ("model", "is_asr"),
  [
    ("qwen3-asr-flash", True),
    ("qwen3.5-omni-flash", True),
    ("qwen-vl-ocr", False),
    ("qwen3.5-omni-flash", False),
  ],
)
async def test_alibaba_recognition_streams_with_usage(wire, monkeypatch, model, is_asr):
  is_omni = model == "qwen3.5-omni-flash"
  prompt = "Speech context" if is_omni else None
  language = "zh" if prompt else None

  wire.respond(
    _events(*_text(" [NO_VISIBLE_TEXT] " if is_omni and not is_asr else " one two "))
  )
  record = Mock()
  monkeypatch.setattr(openai_compatible, "record_response_usage", record)
  dialect = AlibabaModelStudioDialect()
  if is_asr:
    result = await dialect.transcribe(
      CONFIG, model, AUDIO, language=language, prompt=prompt
    )
    assert result == schema.TranscriptionResult(text="one two")
  else:
    expected = "" if is_omni else "one two"
    assert await dialect.ocr(CONFIG, model, IMAGE) == schema.OCRResult(text=expected)
  (body,) = wire.bodies("chat/completions")
  assert body["model"] == model
  assert body["stream"] is True
  assert body["stream_options"] == {"include_usage": True}
  messages = body["messages"]
  if is_asr:
    if is_omni:
      assert body["modalities"] == ["text"]
      assert "asr_options" not in body
      assert messages[0]["role"] == "system"
      assert "Transcribe all spoken words verbatim" in messages[0]["content"]
      assert "speech language is zh" in messages[0]["content"]
      assert "Speech context" in messages[0]["content"]
    else:
      assert "modalities" not in body
      assert len(messages) == 1
      assert body["asr_options"] == {"enable_itn": True}
    assert messages[-1] == {
      "role": "user",
      "content": [
        {
          "type": "input_audio",
          "input_audio": {"data": "data:audio/mpeg;base64,c291bmQ=", "format": "mp3"},
        }
      ],
    }
  else:
    assert "asr_options" not in body
    if is_omni:
      assert body["modalities"] == ["text"]
      (user,) = messages
      image, instruction = user["content"]
      assert "verbatim" in instruction["text"]
      assert "[NO_VISIBLE_TEXT]" in instruction["text"]
    else:
      assert "modalities" not in body
      assert "visible text verbatim" in messages[0]["content"]
      (image,) = messages[1]["content"]
    assert image["image_url"]["url"] == ("data:image/jpeg;base64,cGl4ZWxz")
  operation, usage, reasons = record.call_args.args
  assert operation == ("transcription" if is_asr else "ocr")
  assert usage.prompt_tokens == 8
  assert reasons == ["stop"]


@pytest.mark.parametrize(
  "raw", ["NO_VISIBLE_TEXT", "[NO_VISIBLE_TEXT]", "`NO_VISIBLE_TEXT`."]
)
async def test_alibaba_omni_ocr_strips_bracketless_no_visible_text_sentinel(wire, raw):
  wire.respond(_events(*_text(raw)))
  dialect = AlibabaModelStudioDialect()
  assert await dialect.ocr(CONFIG, "qwen3.5-omni-flash", IMAGE) == schema.OCRResult(text="")
