import httpx
import pydantic
import pytest
from openai.types.responses.response_usage import ResponseUsage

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
_USER = UserMessage.from_text("Find it")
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


@pytest.fixture
def reports(monkeypatch):
  calls = []
  monkeypatch.setattr(
    openai_compatible, "record_response_usage", lambda *args: calls.append(args)
  )
  return calls


def _responses(wire, *outputs, status="completed", incomplete_details=None):
  for output in outputs:
    wire.respond(
      httpx.Response(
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
    )
  return OpenAIResponsesDialect()


def _result(call_id, output):
  return {"type": "function_call_output", "call_id": call_id, "output": output}


def _config(**fields):
  return OpenAIResponsesConfig(api_key=pydantic.SecretStr("test-only"), **fields)


async def test_stateless_reasoning_and_tool_calls_survive_serialized_history(wire, reports):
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
  dialect = _responses(wire, first_output, second_output, [_output_message("Done")])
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

  requests = wire.bodies("responses")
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
    _result("call_a", '{"content":{"found":1},"is_error":false}'),
    _result("call_b", '{"content":"missing","is_error":true}'),
  ]
  assert requests[2]["input"] == requests[1]["input"] + second_output + [
    _result("call_c", '{"content":3,"is_error":false}')
  ]
  usage = ResponseUsage.model_validate(_USAGE)
  assert reports == [
    ("chat", usage, ("tool_calls",)),
    ("chat", usage, ("tool_calls",)),
    ("chat", usage, ("stop",)),
  ]


@pytest.mark.parametrize("choice", [None, "none", "auto", "required"])
async def test_tool_choice_and_optional_reasoning(wire, choice):
  dialect = _responses(wire, [_output_message("Done")])
  await dialect.chat(_config(), _MODEL, (_USER,), (_TOOL,) if choice else (), choice)
  request = wire.bodies("responses")[0]
  assert "reasoning" not in request
  if choice is None:
    assert "tools" not in request
    assert "tool_choice" not in request
  else:
    assert request["tool_choice"] == choice


async def test_responses_ocr_sends_image_with_provider_reasoning(wire, reports):
  dialect = _responses(
    wire, [_reasoning_item(), _output_message(" FIRST LINE\nSECOND LINE ")]
  )

  result = await dialect.ocr(
    _config(reasoning_effort="high"),
    _MODEL,
    ImageContentPart(data=b"frame", mime_type="image/jpeg"),
  )

  assert result.text == "FIRST LINE\nSECOND LINE"
  (request,) = wire.bodies("responses")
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
  assert reports[0][0] == "ocr"


async def test_responses_reasoning_config_is_separate_from_chat_completions(wire):
  config = {"api_key": "test-only", "reasoning_effort": "xhigh"}
  dialect = _responses(wire, [_output_message("Done")])
  await dialect.chat(
    OpenAIResponsesConfig.model_validate(config), _MODEL, (_USER,), (), None
  )
  assert wire.bodies("responses")[0]["reasoning"] == {"effort": "xhigh"}
  with pytest.raises(pydantic.ValidationError, match="reasoning_effort"):
    OpenAICompatibleConfig.model_validate(config)
  with pytest.raises(pydantic.ValidationError, match="reasoning_effort"):
    OpenAIResponsesConfig.model_validate({**config, "reasoning_effort": "unknown"})


async def test_responses_accepts_canonical_history_without_continuation(wire):
  dialect = _responses(wire, [_output_message("Done")])
  assistant = AssistantMessage(
    content="Checking the item",
    tool_calls=(ToolCall(id="call_old", tool="lookup", arguments={"item": "one"}),),
  )
  assert "continuation" not in assistant.model_dump()
  results = ToolResultMessage(results=(ToolResult(tool_call_id="call_old", content=1),))
  await dialect.chat(_config(), _MODEL, (_USER, assistant, results), (_TOOL,), None)
  assert wire.bodies("responses")[0]["input"][1:] == [
    {"role": "assistant", "content": "Checking the item"},
    {
      "type": "function_call",
      "call_id": "call_old",
      "name": "lookup",
      "arguments": '{"item":"one"}',
    },
    _result("call_old", '{"content":1,"is_error":false}'),
  ]


@pytest.mark.parametrize(
  ("output", "error"),
  [
    ([_function_call("call_1", "[]")], "arguments must be a JSON object"),
    ([_reasoning_item(encrypted_content=None)], "has no encrypted content"),
    ([], "returned no output items"),
  ],
)
async def test_invalid_output_is_rejected_and_client_is_closed(wire, output, error):
  dialect = _responses(wire, output)
  with pytest.raises(AIOutputContractError, match=error):
    await dialect.chat(_config(), _MODEL, (_USER,), (), None)


async def test_incomplete_response_records_usage_without_returning_partial_tool_calls(
  wire,
  reports,
):
  dialect = _responses(
    wire,
    [_function_call("call_1", '{"item":"partial"}')],
    status="incomplete",
    incomplete_details={"reason": "max_output_tokens"},
  )
  with pytest.raises(AIOutputContractError, match="did not complete"):
    await dialect.chat(_config(), _MODEL, (_USER,), (_TOOL,), None)
  assert reports == [("chat", ResponseUsage.model_validate(_USAGE), ("length",))]


async def test_responses_rejects_unsupported_input_before_creating_client(wire):
  dialect = _responses(
    wire,
  )
  user = UserMessage(content=(AudioContentPart(data=b"audio", mime_type="audio/mpeg"),))
  with pytest.raises(AIInputUnavailableError, match="audio"):
    await dialect.chat(_config(), _MODEL, (user,), (), None)
  assert not wire.clients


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
