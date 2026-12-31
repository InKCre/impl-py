import pydantic
import pytest

from inkcre_core.business.agent import ThreadState, entries_from_messages
from inkcre_core.schemas.ai import validate_message_history


def test_only_thread_snapshots_can_end_with_a_pending_call():
  def snapshot(*messages):
    return ThreadState.model_validate(
      {
        "model": 1,
        "tools": [],
        "tool_choice": None,
        "max_model_calls_per_turn": 1,
        "messages": messages,
      }
    )

  call = {"id": "a", "tool": "read", "arguments": {}}
  pending = {"type": "assistant", "tool_calls": [call]}
  result = {"type": "tool_result", "results": [{"tool_call_id": "a", "content": 0}]}
  state = snapshot(pending)
  with pytest.raises(ValueError, match="adjacent ToolResultMessage"):
    validate_message_history(state.messages)
  assert not state.discard_pending_call().messages

  complete = snapshot(pending, result)
  assert complete.messages == validate_message_history([pending, result])
  # A restored snapshot might point to an incomplete prefix before a saved result.
  saved = complete.model_dump()
  saved["entries"] = entries_from_messages(complete.messages)
  saved["leaf_id"] = saved["entries"][0].id
  resumed = ThreadState.model_validate(saved).discard_pending_call()
  assert not resumed.messages
  assert resumed.entries[:2] == saved["entries"]

  with pytest.raises(pydantic.ValidationError, match="must be unique"):
    snapshot({"type": "assistant", "tool_calls": [call, call]})
  with pytest.raises(pydantic.ValidationError, match="adjacent ToolResultMessage"):
    snapshot(pending, pending)
  with pytest.raises(pydantic.ValidationError, match="exactly cover"):
    snapshot(
      pending, {"type": "tool_result", "results": [{"tool_call_id": "b", "content": 0}]}
    )
