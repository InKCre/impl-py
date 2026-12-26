import asyncio
import json

import httpx
import pydantic
import pytest
from openai import AsyncOpenAI
from openai.types.responses.response_usage import ResponseUsage

from inkcre_core.business.ai import AIManager, AlibabaModelStudioDialect
from inkcre_core.business.ai.contracts import AIInputUnavailableError, AIOutputContractError
from inkcre_core.business.ai.dialects import openai_compatible
from inkcre_core.business.ai.dialects.openai_compatible import OpenAICompatibleConfig
from inkcre_core.business.ai.dialects.openai_responses import (
  OpenAIResponsesConfig,
  OpenAIResponsesDialect,
)
from inkcre_core.schemas.ai import (
  AssistantMessage,
  AudioContentPart,
  FunctionTool,
  ImageContentPart,
  NamedToolChoice,
  SystemMessage,
  TextContentPart,
  ToolCall,
  ToolResult,
  ToolResultMessage,
  UserMessage,
  validate_message_history,
)


_MODEL = "gpt-6-luna"
_TOOL = FunctionTool(
  id="lookup",
  description="Look up an item",
  input_schema={"type": "object", "properties": {"item": {"type": "string"}}},
)
_USER = UserMessage(content=(TextContentPart(text="Find it"),))
_USAGE = {
  "input_tokens": 12,
  "input_tokens_details": {"cached_tokens": 5},
  "output_tokens": 9,
  "output_tokens_details": {"reasoning_tokens": 7},
  "total_tokens": 21,
}


def _output_message(text, *, phase="final_answer"):
  return {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "status": "completed",
    "phase": phase,
    "content": [{"type": "output_text", "text": text, "annotations": []}],
  }


def _reasoning_item(**fields):
  return {
    "id": "rs_1",
    "type": "reasoning",
    "summary": [],
    "encrypted_content": "encrypted-opaque-test-state",
    **fields,
  }


def _function_call(call_id, arguments):
  return {
    "type": "function_call",
    "id": f"fc_{call_id}",
    "call_id": call_id,
    "name": "lookup",
    "arguments": arguments,
    "status": "completed",
  }


def _wire_dialect(*outputs, status="completed", incomplete_details=None):
  requests = []
  clients = []

  def handle(request: httpx.Request) -> httpx.Response:
    assert request.method == "POST"
    assert request.url.path == "/v1/responses"
    output = outputs[len(requests)]
    requests.append(json.loads(request.content))
    return httpx.Response(
      200,
      json={
        "id": "resp_mock",
        "object": "response",
        "created_at": 0,
        "model": _MODEL,
        "output": output,
        "status": status,
        "incomplete_details": incomplete_details,
        "usage": _USAGE,
      },
    )

  def factory(config: OpenAIResponsesConfig) -> AsyncOpenAI:
    client = AsyncOpenAI(
      api_key=config.api_key.get_secret_value(),
      base_url="https://responses.invalid/v1",
      http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    clients.append(client)
    return client

  return OpenAIResponsesDialect(factory), requests, clients


def _config(**fields):
  return OpenAIResponsesConfig(api_key=pydantic.SecretStr("test-only"), **fields)


def test_stateless_reasoning_and_tool_calls_survive_serialized_history(monkeypatch):
  first_output = [
    _reasoning_item(),
    _output_message("Checking two items", phase="commentary"),
    _function_call("call_a", '{"item": "one"}'),
    _function_call("call_b", '{"item": "two"}'),
  ]
  second_output = [
    _reasoning_item(id="rs_2", encrypted_content="encrypted-next-state"),
    _function_call("call_c", '{"item": "three"}'),
  ]
  dialect, requests, clients = _wire_dialect(
    first_output, second_output, [_output_message("Done")]
  )
  recorded_usage = []
  monkeypatch.setattr(
    openai_compatible, "record_response_usage", lambda *args: recorded_usage.append(args)
  )
  initial = (
    SystemMessage(content="Use the lookup tool"),
    UserMessage(
      content=(
        TextContentPart(text="What is shown?"),
        ImageContentPart(data=b"image", mime_type="image/png"),
      ),
    ),
  )
  config = _config(reasoning_effort="high")
  choice = NamedToolChoice(tool=_TOOL.id)

  async def execute():
    first = await dialect.chat(config, _MODEL, initial, (_TOOL,), choice)
    assert first.content == "Checking two items"
    assert first.tool_calls == (
      ToolCall(id="call_a", tool="lookup", arguments={"item": "one"}),
      ToolCall(id="call_b", tool="lookup", arguments={"item": "two"}),
    )
    persisted = first.model_dump_json()
    assert "encrypted-opaque-test-state" not in repr(first)
    history = validate_message_history(
      initial
      + (
        AssistantMessage.model_validate_json(persisted),
        ToolResultMessage(
          results=(
            ToolResult(tool_call_id="call_a", content={"found": 1}),
            ToolResult(tool_call_id="call_b", content="missing", is_error=True),
          ),
        ),
      )
    )
    second = await dialect.chat(config, _MODEL, history, (_TOOL,), "auto")
    assert second.content is None
    assert [call.id for call in second.tool_calls] == ["call_c"]
    third = await dialect.chat(
      config,
      _MODEL,
      history
      + (
        second,
        ToolResultMessage(results=(ToolResult(tool_call_id="call_c", content=3),)),
      ),
      (_TOOL,),
      "auto",
    )
    assert third.content == "Done"
    assert third.tool_calls == ()

  asyncio.run(execute())

  assert all(client.is_closed() for client in clients)
  assert all(request["reasoning"] == {"effort": "high"} for request in requests)
  assert all(request["store"] is False for request in requests)
  assert all(request["stream"] is False for request in requests)
  assert all(request["include"] == ["reasoning.encrypted_content"] for request in requests)
  assert all("previous_response_id" not in request for request in requests)
  assert requests[0]["tools"] == [
    {
      "type": "function",
      "name": "lookup",
      "description": _TOOL.description,
      "parameters": _TOOL.input_schema,
      "strict": False,
    }
  ]
  assert requests[0]["tool_choice"] == {"type": "function", "name": "lookup"}
  assert requests[0]["input"] == [
    {"role": "system", "content": "Use the lookup tool"},
    {
      "role": "user",
      "content": [
        {"type": "input_text", "text": "What is shown?"},
        {
          "type": "input_image",
          "image_url": "data:image/png;base64,aW1hZ2U=",
          "detail": "auto",
        },
      ],
    },
  ]
  assert requests[1]["input"] == requests[0]["input"] + first_output + [
    {
      "type": "function_call_output",
      "call_id": "call_a",
      "output": '{"content":{"found":1},"is_error":false}',
    },
    {
      "type": "function_call_output",
      "call_id": "call_b",
      "output": '{"content":"missing","is_error":true}',
    },
  ]
  assert requests[2]["input"] == requests[1]["input"] + second_output + [
    {
      "type": "function_call_output",
      "call_id": "call_c",
      "output": '{"content":3,"is_error":false}',
    }
  ]
  usage = ResponseUsage.model_validate(_USAGE)
  assert recorded_usage == [
    ("chat", usage, ("tool_calls",)),
    ("chat", usage, ("tool_calls",)),
    ("chat", usage, ("stop",)),
  ]


@pytest.mark.parametrize("choice", [None, "none", "auto", "required"])
def test_tool_choice_and_optional_reasoning(choice):
  dialect, requests, _ = _wire_dialect([_output_message("Done")])
  asyncio.run(dialect.chat(_config(), _MODEL, (_USER,), (_TOOL,) if choice else (), choice))
  request = requests[0]
  assert "reasoning" not in request
  if choice is None:
    assert "tools" not in request
    assert "tool_choice" not in request
  else:
    assert request["tool_choice"] == choice


def test_responses_ocr_sends_image_with_provider_reasoning(monkeypatch):
  dialect, requests, clients = _wire_dialect(
    [_reasoning_item(), _output_message(" FIRST LINE\nSECOND LINE ")]
  )
  usage = []
  monkeypatch.setattr(
    openai_compatible, "record_response_usage", lambda *args: usage.append(args)
  )

  result = asyncio.run(
    dialect.ocr(
      _config(reasoning_effort="high"),
      _MODEL,
      ImageContentPart(data=b"frame", mime_type="image/jpeg"),
    )
  )

  assert result.text == "FIRST LINE\nSECOND LINE"
  (request,) = requests
  assert request["model"] == _MODEL
  assert request["reasoning"] == {"effort": "high"}
  assert request["input"][0]["role"] == "system"
  assert "visible text verbatim" in request["input"][0]["content"]
  assert request["input"][1]["content"] == [
    {
      "type": "input_image",
      "image_url": "data:image/jpeg;base64,ZnJhbWU=",
      "detail": "auto",
    }
  ]
  assert request["store"] is False and "tools" not in request
  assert clients[0].is_closed()
  assert usage[0][0] == "ocr"


def test_responses_transcribe_uses_audio_transcriptions_endpoint(monkeypatch):
  requests = []
  clients = []

  def handle(request: httpx.Request) -> httpx.Response:
    requests.append(request)
    return httpx.Response(
      200,
      json={
        "text": "Hello from responses provider",
        "language": "en",
        "segments": [{"start": 0.5, "end": 2.25, "text": "Hello from responses provider"}],
      },
    )

  def factory(config: OpenAIResponsesConfig) -> AsyncOpenAI:
    client = AsyncOpenAI(
      api_key=config.api_key.get_secret_value(),
      base_url="https://responses.invalid/v1",
      http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    clients.append(client)
    return client

  dialect = OpenAIResponsesDialect(factory)
  usage = []
  monkeypatch.setattr(
    openai_compatible, "record_response_usage", lambda *args: usage.append(args)
  )

  result = asyncio.run(
    dialect.transcribe(
      _config(reasoning_effort="high"),
      "gpt-4o-transcribe",
      AudioContentPart(data=b"RIFFdata", mime_type="audio/wav"),
      language="en",
      prompt="technical terms",
    )
  )

  assert result.text == "Hello from responses provider"
  assert result.language == "en"
  assert len(result.segments) == 1
  assert result.segments[0].start_ms == 500
  assert result.segments[0].end_ms == 2250
  (request,) = requests
  assert request.method == "POST"
  assert request.url.path == "/v1/audio/transcriptions"
  assert b"gpt-4o-transcribe" in request.content
  assert b'filename="audio.wav"' in request.content
  assert clients[0].is_closed()
  assert usage == [("transcription", None, ())]
  assert "audio" in dialect.supported_input_modalities["transcription"]
  assert "timestamps" in dialect.supported_features["transcription"]


def test_dialect_registration_uses_the_adapter_input_type(monkeypatch):
  monkeypatch.setattr(AIManager, "_DIALECTS", {})
  register = AIManager.register_dialect("test")
  with pytest.raises(TypeError, match="OpenAIResponsesConfig"):
    AIManager.register_dialect("test", config_model=OpenAICompatibleConfig)(
      OpenAIResponsesDialect
    )
  assert register(OpenAIResponsesDialect) is OpenAIResponsesDialect
  assert AIManager._registration("test").config_model is OpenAIResponsesConfig
  AIManager.register_dialect("derived")(AlibabaModelStudioDialect)
  assert AIManager._registration("derived").config_model is OpenAICompatibleConfig


def test_responses_reasoning_config_is_separate_from_chat_completions():
  config = {"api_key": "test-only", "reasoning_effort": "xhigh"}
  dialect, requests, _ = _wire_dialect([_output_message("Done")])
  asyncio.run(
    dialect.chat(OpenAIResponsesConfig.model_validate(config), _MODEL, (_USER,), (), None)
  )
  assert requests[0]["reasoning"] == {"effort": "xhigh"}
  with pytest.raises(pydantic.ValidationError, match="reasoning_effort"):
    OpenAICompatibleConfig.model_validate(config)
  with pytest.raises(pydantic.ValidationError, match="reasoning_effort"):
    OpenAIResponsesConfig.model_validate({**config, "reasoning_effort": "unknown"})


def test_responses_accepts_canonical_history_without_continuation():
  dialect, requests, _ = _wire_dialect([_output_message("Done")])
  assistant = AssistantMessage(
    content="Checking the item",
    tool_calls=(ToolCall(id="call_old", tool="lookup", arguments={"item": "one"}),),
  )
  assert "continuation" not in assistant.model_dump()
  results = ToolResultMessage(results=(ToolResult(tool_call_id="call_old", content=1),))
  asyncio.run(dialect.chat(_config(), _MODEL, (_USER, assistant, results), (_TOOL,), None))
  assert requests[0]["input"][1:] == [
    {"role": "assistant", "content": "Checking the item"},
    {
      "type": "function_call",
      "call_id": "call_old",
      "name": "lookup",
      "arguments": '{"item":"one"}',
    },
    {
      "type": "function_call_output",
      "call_id": "call_old",
      "output": '{"content":1,"is_error":false}',
    },
  ]


@pytest.mark.parametrize(
  ("output", "error"),
  [
    ([_function_call("call_1", "[]")], "arguments must be a JSON object"),
    ([_reasoning_item(encrypted_content=None)], "has no encrypted content"),
    ([], "returned no output items"),
  ],
)
def test_invalid_output_is_rejected_and_client_is_closed(output, error):
  dialect, _, clients = _wire_dialect(output)
  with pytest.raises(AIOutputContractError, match=error):
    asyncio.run(dialect.chat(_config(), _MODEL, (_USER,), (), None))
  assert clients[0].is_closed()


def test_incomplete_response_records_usage_without_returning_partial_tool_calls(
  monkeypatch,
):
  dialect, _, _ = _wire_dialect(
    [_function_call("call_1", '{"item":"partial"}')],
    status="incomplete",
    incomplete_details={"reason": "max_output_tokens"},
  )
  records = []
  monkeypatch.setattr(
    openai_compatible, "record_response_usage", lambda *args: records.append(args)
  )
  with pytest.raises(AIOutputContractError, match="did not complete"):
    asyncio.run(dialect.chat(_config(), _MODEL, (_USER,), (_TOOL,), None))
  assert records == [("chat", ResponseUsage.model_validate(_USAGE), ("length",))]


def test_responses_rejects_unsupported_input_before_creating_client():
  dialect, _, clients = _wire_dialect()
  user = UserMessage(content=(AudioContentPart(data=b"audio", mime_type="audio/mpeg"),))
  with pytest.raises(AIInputUnavailableError, match="audio"):
    asyncio.run(dialect.chat(_config(), _MODEL, (user,), (), None))
  assert clients == []


def test_response_usage_reports_cache_reasoning_and_totals(monkeypatch):
  from unittest.mock import Mock

  from inkcre_core.business.ai import telemetry
  from inkcre_core.libs.obsrv import telemetry as obsrv

  span = Mock()
  count = Mock()
  monkeypatch.setattr(telemetry, "is_enabled", lambda: True)
  monkeypatch.setattr(telemetry.trace, "get_current_span", lambda: span)
  monkeypatch.setattr(obsrv, "record_event", count)
  telemetry.record_response_usage("chat", ResponseUsage.model_validate(_USAGE))
  attrs = dict(call.args for call in span.set_attribute.call_args_list)
  assert attrs["gen_ai.usage.input_tokens"] == 12
  assert attrs["gen_ai.usage.output_tokens"] == 9
  assert attrs["gen_ai.usage.cache_read.input_tokens"] == 5
  assert attrs["gen_ai.usage.reasoning.output_tokens"] == 7
  count.assert_called_once_with(
    "ai.usage", {"inkcre.operation": "chat", "input_tokens": 12, "output_tokens": 9}
  )
  assert (
    telemetry.model_attributes(_MODEL, "core.openai-responses.v1", 1)[
      "gen_ai.provider.name"
    ]
    == "openai"
  )
