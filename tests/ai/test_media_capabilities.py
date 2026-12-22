"""Offline canonical routing and wire-level ASR/OCR tests."""

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from typing import cast
from unittest.mock import AsyncMock, Mock

import httpx
from openai import AsyncOpenAI
import pydantic
import pytest

from app.schemas.ai import OCRResult as LegacyOCRResult
from inkcre_core.business.agent import (
  READ_TOOL_OUTPUT_TOOL,
  AgentManager,
  AgentRuntimeConfig,
  ToolOutputTruncationConfig,
)
from inkcre_core.business.ai import (
  AICapabilityUnavailableError,
  AIExecutionRequirement,
  AIFeatureUnavailableError,
  AIInputUnavailableError,
  AIManager,
  AIModelDisabledError,
  AIModelNotFoundError,
  AIOutputContractError,
  AIProviderDisabledError,
  AIProviderNotFoundError,
  AlibabaModelStudioDialect,
  InvalidAIProviderConfigError,
  OpenAICompatibleConfig,
  OpenAICompatibleDialect,
  UnknownAIDialectError,
)
from inkcre_core.business.ai import main as ai, requirements
from inkcre_core.business.ai.dialects import openai_compatible
from inkcre_core.libs.obsrv import telemetry
from inkcre_core.schemas.agent import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  AssistantMessage,
  AudioContentPart,
  ChatCapability,
  EmbeddingCapability,
  FunctionTool,
  ImageContentPart,
  OCRCapability,
  OCRResult,
  TextContentPart,
  TranscriptionCapability,
  TranscriptionResult,
  TranscriptionSegment,
  UserMessage,
  normalize_capabilities,
)


OPENAI = "core.openai-compatible.v1"
ALIBABA = "core.alibaba-model-studio.v1"
AUDIO = AudioContentPart(data=b"sound", mime_type="audio/mpeg")
IMAGE = ImageContentPart(data=b"pixels", mime_type="image/jpeg")
ASR = TranscriptionCapability(
  input_modalities=("audio",), output_modalities=("text",), features=("timestamps",)
)
OCR = OCRCapability(input_modalities=("image",), output_modalities=("text",))
CONFIG = OpenAICompatibleConfig(api_key=pydantic.SecretStr("test-key"))


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> AsyncOpenAI:
  return AsyncOpenAI(
    base_url="https://ai.example/v1",
    api_key="test-key",
    http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    max_retries=0,
  )


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch):
  models = {
    41: AIModelModel(id=41, provider=7, native_model_id="exact-asr", capabilities=(ASR,)),
    42: AIModelModel(id=42, provider=7, native_model_id="exact-ocr", capabilities=(OCR,)),
  }
  providers = {
    7: AIProviderModel(
      id=7, name="provider", dialect=OPENAI, config={"api_key": "test-key"}
    )
  }

  class Catalog:
    async def get_model(self, model_id: int) -> AIModelModel | None:
      return models.get(model_id)

    async def execution_records(
      self, id_: int
    ) -> tuple[AIModelModel | None, AIProviderModel | None]:
      model = models.get(id_)
      return model, providers.get(model.provider) if model else None

  @asynccontextmanager
  async def uow():
    yield Catalog()

  monkeypatch.setattr(ai, "ai_uow", uow)
  monkeypatch.setattr(ai, "ai_read_uow", uow)
  return models, providers


def test_canonical_capabilities_and_segment_validation():
  assert LegacyOCRResult is OCRResult
  assert normalize_capabilities((ASR.model_dump(), OCR.model_dump())) == (OCR, ASR)
  with pytest.raises(pydantic.ValidationError, match="duplicate"):
    AIModelModel.model_validate(
      {"provider": 7, "native_model_id": "duplicate", "capabilities": (ASR, ASR)}
    )
  for start, end in ((-1, 0), (1, 0), (0, -1)):
    with pytest.raises(pydantic.ValidationError):
      TranscriptionSegment(start_ms=start, end_ms=end, text="words")
  segment = TranscriptionSegment(start_ms=0, end_ms=0, text="words")
  with pytest.raises(pydantic.ValidationError, match="frozen"):
    setattr(segment, "text", "other")


@pytest.mark.parametrize("declared", [ASR, OCR])
def test_manager_executes_only_the_selected_model(
  async_runner,
  monkeypatch,
  catalog,
  declared: TranscriptionCapability | OCRCapability,
):
  capability = declared.type
  model_id = 41 if capability == "transcription" else 42
  events = Mock()
  monkeypatch.setattr(telemetry, "record_event", events)
  assert not telemetry.is_enabled()

  def handle(request: httpx.Request) -> httpx.Response:
    if capability == "transcription":
      assert b"exact-asr" in request.content
      return httpx.Response(200, json={"text": "  spoken  "})
    assert json.loads(request.content)["model"] == "exact-ocr"
    return httpx.Response(200, json=_chat_response(" visible "))

  client = _client(handle)
  registration = AIManager._registration(OPENAI)
  monkeypatch.setitem(
    AIManager._DIALECTS,
    OPENAI,
    replace(registration, adapter=OpenAICompatibleDialect(lambda _: client)),
  )
  requirement = AIExecutionRequirement(
    capability,
    frozenset(declared.input_modalities),
    frozenset(declared.output_modalities),
    frozenset(declared.features),
  )
  assert async_runner.run(AIManager.can_execute(model_id, requirement))
  events.assert_not_called()
  if capability == "transcription":
    assert async_runner.run(AIManager.transcribe(model_id, AUDIO)).text == "  spoken  "
    totals = {}
  else:
    assert async_runner.run(AIManager.ocr(model_id, IMAGE)).text == "visible"
    totals = {"input_tokens": 3, "output_tokens": 1}
  assert client.is_closed()
  usage, operation = events.call_args_list
  assert usage.args == ("ai.usage", {"inkcre.operation": capability, **totals})
  assert "inkcre.ai.usage.input.source" not in operation.args[1]


@pytest.mark.parametrize("declared", [ASR, OCR])
@pytest.mark.parametrize(
  "case",
  [
    ("model_missing", AIModelNotFoundError),
    ("model_disabled", AIModelDisabledError),
    ("provider_missing", AIProviderNotFoundError),
    ("provider_disabled", AIProviderDisabledError),
    ("unknown_dialect", UnknownAIDialectError),
    ("invalid_config", InvalidAIProviderConfigError),
    ("capability_missing", AICapabilityUnavailableError),
    ("input_unavailable", AICapabilityUnavailableError),
    ("output_unavailable", AICapabilityUnavailableError),
    ("dialect_input_unavailable", AIInputUnavailableError),
  ],
)
def test_manager_rejects_unavailable_exact_target(
  async_runner,
  monkeypatch,
  catalog,
  declared: TranscriptionCapability | OCRCapability,
  case: tuple[str, type[Exception]],
):
  failure, error_type = case
  models, providers = catalog
  capability = declared.type
  model_id = 41 if capability == "transcription" else 42
  model, provider = models[model_id], providers[7]
  if failure == "model_missing":
    model_id = 999
  elif failure == "model_disabled":
    model.enabled = False
  elif failure == "provider_missing":
    model.provider = 999
  elif failure == "provider_disabled":
    provider.enabled = False
  elif failure == "unknown_dialect":
    provider.dialect = "test.unregistered.v1"
  elif failure == "invalid_config":
    provider.config = {}
  elif failure == "capability_missing":
    model.capabilities = ()
  elif failure == "input_unavailable":
    model.capabilities = (declared.model_copy(update={"input_modalities": ("text",)}),)
  elif failure == "output_unavailable":
    model.capabilities = (declared.model_copy(update={"output_modalities": ("image",)}),)
  elif failure == "dialect_input_unavailable":
    adapter = AIManager._registration(OPENAI).adapter
    monkeypatch.setattr(adapter, "supported_input_modalities", {})

  # No invalid target may start a request, even when another model exists.
  factory = Mock(side_effect=AssertionError("unexpected client"))
  monkeypatch.setattr(AIManager._registration(OPENAI).adapter, "_client_factory", factory)
  requirement = AIExecutionRequirement(
    capability, frozenset(declared.input_modalities), frozenset(declared.output_modalities)
  )
  assert not async_runner.run(AIManager.can_execute(model_id, requirement))
  with pytest.raises(error_type):
    if capability == "transcription":
      async_runner.run(AIManager.transcribe(model_id, AUDIO))
    else:
      async_runner.run(AIManager.ocr(model_id, IMAGE))
  factory.assert_not_called()


def test_media_type_required_and_alibaba_has_no_timestamps(async_runner, catalog):
  _, providers = catalog
  providers[7].dialect = ALIBABA
  requirement = AIExecutionRequirement(
    "transcription", frozenset({"audio"}), frozenset({"text"})
  )
  assert async_runner.run(AIManager.can_execute(41, requirement))
  assert not async_runner.run(
    AIManager.can_execute(41, replace(requirement, features=frozenset({"timestamps"})))
  )
  with pytest.raises(AIInputUnavailableError, match="AudioContentPart"):
    async_runner.run(AIManager.transcribe(41, cast(AudioContentPart, IMAGE)))
  with pytest.raises(AIInputUnavailableError, match="ImageContentPart"):
    async_runner.run(AIManager.ocr(42, cast(ImageContentPart, AUDIO)))


def test_chat_checks_the_whole_history_and_effective_tools(
  async_runner, catalog, monkeypatch
):
  models, _ = catalog
  chat = ChatCapability(input_modalities=("text",), output_modalities=("text",))
  models[41].capabilities = (chat,)
  agent = AgentDefinitionModel(
    name="reader", system_prompt="sys", model=41, tools=(), max_model_calls_per_turn=1
  )
  monkeypatch.setattr(AgentManager, "get_definition", AsyncMock(return_value=agent))
  send = AsyncMock(return_value=AssistantMessage(content="done"))
  monkeypatch.setattr(AIManager._registration(OPENAI).adapter, "chat", send)
  text = UserMessage(content=(TextContentPart(text="question"),))
  history = (UserMessage(content=(IMAGE,)), AssistantMessage(content="seen"), text)
  assert async_runner.run(AgentManager.can_execute(1, "text"))
  assert not async_runner.run(AgentManager.can_execute(1, "image"))
  with pytest.raises(AICapabilityUnavailableError):
    async_runner.run(AIManager.chat(41, history))

  async def run(runtime: AgentRuntimeConfig):
    thread = await AgentManager.create_thread(1, runtime=runtime)
    await thread.start_turn(text)

  reader = AgentRuntimeConfig(truncation=ToolOutputTruncationConfig(expose_reader="always"))
  with pytest.raises(AIFeatureUnavailableError):
    async_runner.run(run(reader))
  agent.tool_choice = "auto"
  assert not async_runner.run(AgentManager.can_execute(1, "text"))
  models[41].capabilities = (chat.model_copy(update={"features": ("tool_calling",)}),)
  assert async_runner.run(AgentManager.can_execute(1, "text"))
  with pytest.raises(ValueError, match="requires at least one Tool"):
    async_runner.run(run(AgentRuntimeConfig()))
  send.assert_not_awaited()
  async_runner.run(run(reader))
  (call,) = send.await_args_list
  assert [tool.id for tool in call.args[3]] == [READ_TOOL_OUTPUT_TOOL]


def test_embedding_advertisement_only_gates_preflight(async_runner, catalog, monkeypatch):
  models, _ = catalog
  models[41].capabilities = (
    EmbeddingCapability(input_modalities=("text",), output_modalities=("vector",)),
  )
  adapter = AIManager._registration(OPENAI).adapter
  embed = AsyncMock(return_value=((1.0, 0.0),))
  monkeypatch.setattr(adapter, "embed", embed)
  monkeypatch.setattr(adapter, "supported_input_modalities", {})
  assert not async_runner.run(AIManager.can_execute(41, requirements.EMBEDDING))
  embed.assert_not_awaited()
  assert async_runner.run(AIManager.embed(41, ("text",), 2)) == ((1.0, 0.0),)
  with pytest.raises(AIOutputContractError, match="dimension"):
    async_runner.run(AIManager.embed(41, ("text",), 3))


def _chat_response(content: str | None) -> dict:
  return {
    "id": "completion",
    "model": "example",
    "object": "chat.completion",
    "created": 1,
    "choices": [
      {
        "index": 0,
        "message": {"role": "assistant", "content": content},
        "finish_reason": "stop",
      }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
  }


def test_openai_verbose_transcription_multipart(async_runner, monkeypatch):
  def handle(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/v1/audio/transcriptions"
    assert request.method == "POST"
    assert request.headers["content-type"].startswith("multipart/form-data;")
    for part in (
      b'name="file"; filename="audio.mp3"',
      b"Content-Type: audio/mpeg",
      b"sound",
      b"whisper-1",
      b"verbose_json",
      b'name="language"\r\n\r\nen',
      b'name="prompt"\r\n\r\nNames',
    ):
      assert part in request.content
    return httpx.Response(
      200,
      json={
        "text": "speech",
        "language": "english",
        "duration": 2.5,
        "segments": [{"start": 0.1236, "end": 2.5, "text": " speech"}],
        "usage": {"type": "duration", "seconds": 3},
      },
    )

  record = Mock()
  monkeypatch.setattr(openai_compatible, "record_response_usage", record)
  client = _client(handle)
  result = async_runner.run(
    OpenAICompatibleDialect(lambda _: client).transcribe(
      CONFIG, "whisper-1", AUDIO, language="en", prompt="Names"
    )
  )
  assert result == TranscriptionResult(
    text="speech",
    language="english",
    segments=(TranscriptionSegment(start_ms=124, end_ms=2500, text=" speech"),),
  )
  assert client.is_closed()
  assert record.call_args.args[0] == "transcription"
  assert record.call_args.args[1].seconds == 3


@pytest.mark.parametrize("shape", ["string", "json", "malformed", "http_error"])
def test_openai_transcription_response_variants(async_runner, shape):
  def handle(request: httpx.Request) -> httpx.Response:
    assert b'name="language"' not in request.content
    assert b'name="prompt"' not in request.content
    if shape == "string":
      return httpx.Response(200, text="speech")
    if shape == "json":
      return httpx.Response(200, json={"text": "speech"})
    if shape == "malformed":
      return httpx.Response(
        200,
        json={
          "text": "speech",
          "segments": [
            {"start": 3.0, "end": 2.0, "text": "wrong"},
          ],
        },
      )
    return httpx.Response(400, json={"error": "failed"})

  client = _client(handle)
  dialect = OpenAICompatibleDialect(lambda _: client)
  if shape in {"string", "json"}:
    assert async_runner.run(dialect.transcribe(CONFIG, "asr", AUDIO)) == (
      TranscriptionResult(text="speech")
    )
  else:
    import openai

    expected = AIOutputContractError if shape == "malformed" else openai.BadRequestError
    with pytest.raises(expected):
      async_runner.run(dialect.transcribe(CONFIG, "asr", AUDIO))
  assert client.is_closed()


@pytest.mark.parametrize(
  ("prompt", "response"), [(None, " text \n"), ("Read labels", None)]
)
def test_openai_ocr_vision_wire_and_empty_result(async_runner, prompt, response):
  def handle(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/v1/chat/completions"
    body = json.loads(request.content)
    assert body["model"] == "vision"
    assert body["stream"] is False
    instruction, image = body["messages"]
    assert instruction["role"] == "system"
    if prompt is None:
      assert "visible text verbatim" in instruction["content"]
      assert "without commentary" in instruction["content"]
    else:
      assert instruction["content"] == prompt
    assert image == {
      "role": "user",
      "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,cGl4ZWxz"}}
      ],
    }
    return httpx.Response(200, json=_chat_response(response))

  client = _client(handle)
  dialect = OpenAICompatibleDialect(lambda _: client)
  assert async_runner.run(dialect.ocr(CONFIG, "vision", IMAGE, prompt=prompt)).text == (
    (response or "").strip()
  )
  assert client.is_closed()


def _sse(*contents: str) -> str:
  chunks: list[dict[str, pydantic.JsonValue]] = [
    {"choices": [{"index": 0, "delta": {"content": content}}]} for content in contents
  ]
  chunks.extend(
    [
      {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
      {
        "choices": [],
        "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
      },
    ]
  )
  return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


@pytest.mark.parametrize("interrupted", [False, True])
def test_stream_reports_last_known_usage_once_and_closes(
  async_runner, monkeypatch, interrupted
):
  async def stream():
    yield b'data: {"choices": [], "usage": {"prompt_tokens": 3}}\n\n'
    yield _sse("text").removesuffix("data: [DONE]\n\n").encode()
    if interrupted:
      raise asyncio.CancelledError
    yield b"data: [DONE]\n\n"

  client = _client(
    lambda _: httpx.Response(
      200, content=stream(), headers={"content-type": "text/event-stream"}
    )
  )
  events = Mock()
  monkeypatch.setattr(telemetry, "record_event", events)
  request = AlibabaModelStudioDialect(lambda _: client).ocr(CONFIG, "qwen", IMAGE)
  if interrupted:
    with pytest.raises(asyncio.CancelledError):
      async_runner.run(request)
  else:
    assert async_runner.run(request).text == "text"
  assert client.is_closed()
  events.assert_called_once_with(
    "ai.usage", {"inkcre.operation": "ocr", "input_tokens": 8, "output_tokens": 2}
  )


def test_usage_failure_does_not_replace_embedding_result_or_prevent_close(
  async_runner, monkeypatch
):
  payload = {"data": [{"index": 0, "embedding": [0.5]}], "usage": {"prompt_tokens": 4}}
  client = _client(lambda _: httpx.Response(200, json=payload))
  events = Mock(side_effect=RuntimeError("observation unavailable"))
  monkeypatch.setattr(telemetry, "record_event", events)
  dialect = OpenAICompatibleDialect(lambda _: client)
  assert async_runner.run(dialect.embed(CONFIG, "vector", ("text",), 1)) == ((0.5,),)
  events.assert_called_once_with(
    "ai.usage", {"inkcre.operation": "embeddings", "input_tokens": 4}
  )
  assert client.is_closed()


@pytest.mark.parametrize("model", ["qwen-plus", "qwen3.5-omni-flash"])
def test_alibaba_chat_requests_text_modalities(async_runner, model):
  tool = FunctionTool(id="record_video_organization", description="Record", input_schema={})

  def handle(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    assert body["modalities"] == ["text"]
    assert body["tools"][0]["function"]["name"] == tool.id
    delta = {
      "choices": [
        {
          "index": 0,
          "delta": {
            "tool_calls": [
              {
                "index": 0,
                "id": "live-tool",
                "function": {"name": tool.id, "arguments": '{"video_block_id": 42}'},
              }
            ]
          },
          "finish_reason": "tool_calls",
        }
      ]
    }
    return httpx.Response(
      200,
      text=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n\n",
      headers={"content-type": "text/event-stream"},
    )

  dialect = AlibabaModelStudioDialect(lambda _: _client(handle))
  message = UserMessage(content=(TextContentPart(text="Record video 42."),))
  result = async_runner.run(dialect.chat(CONFIG, model, (message,), (tool,), None))
  (call,) = result.tool_calls
  assert call.tool == tool.id and call.arguments == {"video_block_id": 42}


@pytest.mark.parametrize(
  ("model", "is_asr"),
  [
    ("qwen3-asr-flash", True),
    ("qwen3.5-omni-flash", True),
    ("qwen-vl-ocr", False),
    ("qwen3.5-omni-flash", False),
  ],
)
def test_alibaba_recognition_streams_with_usage(async_runner, monkeypatch, model, is_asr):
  is_omni = model == "qwen3.5-omni-flash"
  prompt = "Speech context" if is_omni else None
  language = "zh" if prompt else None

  def handle(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/v1/chat/completions"
    body = json.loads(request.content)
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
    return httpx.Response(
      200,
      text=_sse(" [NO_VISIBLE_TEXT] " if is_omni and not is_asr else " one two "),
      headers={"content-type": "text/event-stream"},
    )

  record = Mock()
  monkeypatch.setattr(openai_compatible, "record_response_usage", record)
  client = _client(handle)
  dialect = AlibabaModelStudioDialect(lambda _: client)
  if is_asr:
    result = async_runner.run(
      dialect.transcribe(CONFIG, model, AUDIO, language=language, prompt=prompt)
    )
    assert result == TranscriptionResult(text="one two")
  else:
    expected = "" if is_omni else "one two"
    assert async_runner.run(dialect.ocr(CONFIG, model, IMAGE)) == OCRResult(text=expected)
  assert client.is_closed()
  operation, usage, reasons = record.call_args.args
  assert operation == ("transcription" if is_asr else "ocr")
  assert usage.prompt_tokens == 8
  assert reasons == ["stop"]


@pytest.mark.parametrize(
  "raw", ["NO_VISIBLE_TEXT", "[NO_VISIBLE_TEXT]", "`NO_VISIBLE_TEXT`."]
)
def test_alibaba_omni_ocr_strips_bracketless_no_visible_text_sentinel(async_runner, raw):
  client = _client(
    lambda _request: httpx.Response(
      200, text=_sse(raw), headers={"content-type": "text/event-stream"}
    )
  )
  dialect = AlibabaModelStudioDialect(lambda _: client)
  assert async_runner.run(dialect.ocr(CONFIG, "qwen3.5-omni-flash", IMAGE)) == OCRResult(
    text=""
  )
  assert client.is_closed()


def test_alibaba_stream_chat_separates_distinct_tool_call_ids_reusing_index(async_runner):
  from inkcre_core.schemas.ai import TextContentPart, ToolCall, UserMessage

  events = [
    {
      "id": "c1",
      "object": "chat.completion.chunk",
      "created": 1,
      "model": "qwen3.5-omni-flash",
      "choices": [
        {
          "index": 0,
          "delta": {
            "tool_calls": [
              {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "resolver", "arguments": '{"a":'},
              }
            ]
          },
          "finish_reason": None,
        }
      ],
    },
    {
      "id": "c1",
      "object": "chat.completion.chunk",
      "created": 1,
      "model": "qwen3.5-omni-flash",
      "choices": [
        {
          "index": 0,
          "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
          "finish_reason": None,
        }
      ],
    },
    {
      "id": "c1",
      "object": "chat.completion.chunk",
      "created": 1,
      "model": "qwen3.5-omni-flash",
      "choices": [
        {
          "index": 0,
          "delta": {
            "tool_calls": [
              {
                "index": 0,
                "id": "call_2",
                "type": "function",
                "function": {"name": "submit_graph", "arguments": '{"b":2}'},
              }
            ]
          },
          "finish_reason": "tool_calls",
        }
      ],
    },
  ]
  sse = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in events) + "data: [DONE]\n\n"
  client = _client(
    lambda _request: httpx.Response(
      200, text=sse, headers={"content-type": "text/event-stream"}
    )
  )
  dialect = AlibabaModelStudioDialect(lambda _: client)
  result = async_runner.run(
    dialect.chat(
      CONFIG,
      "qwen3.5-omni-flash",
      (UserMessage(content=(TextContentPart(text="hi"),)),),
      (),
      None,
    )
  )
  assert result.tool_calls == (
    ToolCall(id="call_1", tool="resolver", arguments={"a": 1}),
    ToolCall(id="call_2", tool="submit_graph", arguments={"b": 2}),
  )
  assert client.is_closed()
