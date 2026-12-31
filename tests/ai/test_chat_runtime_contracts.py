import pydantic
import pytest

from inkcre_core.business.ai.dialects.openai_compatible import OpenAICompatibleDialect
from inkcre_core.schemas.ai import (
  AssistantMessage,
  ChatCapability,
  ToolCall,
  ToolResult,
  ToolResultMessage,
)
from inkcre_core.schemas.ai.main import AICapabilitiesType


def test_chat_context_window_validation_and_storage():
  payload = {"type": "chat", "input_modalities": ["text"], "output_modalities": ["text"]}
  codec = AICapabilitiesType()
  old_capability = codec.process_result_value([payload], None)[0]
  assert isinstance(old_capability, ChatCapability)
  assert old_capability.context_window_tokens is None
  assert "context_window_tokens" not in codec.process_bind_param([old_capability], None)[0]

  with pytest.raises(pydantic.ValidationError, match="context_window_tokens"):
    ChatCapability.model_validate({**payload, "context_window_tokens": 1_023})
  capability = ChatCapability.model_validate({**payload, "context_window_tokens": 1_024})
  encoded = codec.process_bind_param([capability], None)
  assert encoded[0]["context_window_tokens"] == 1_024
  assert codec.process_result_value(encoded, None) == (capability,)


def test_openai_assistant_only_sends_tool_calls_when_present():
  plain, calling, result = OpenAICompatibleDialect._message_params(
    (
      AssistantMessage(content="ready"),
      AssistantMessage(
        tool_calls=(ToolCall(id="one", tool="echo", arguments={"a": "你🌿"}),)
      ),
      ToolResultMessage(results=(ToolResult(tool_call_id="one", content="你🌿"),)),
    )
  )
  assert plain == {"role": "assistant", "content": "ready"}
  assert calling == {
    "role": "assistant",
    "content": None,
    "tool_calls": [
      {
        "id": "one",
        "type": "function",
        "function": {"name": "echo", "arguments": '{"a":"你🌿"}'},
      }
    ],
  }
  assert result["content"] == '{"content":"你🌿","is_error":false}'
