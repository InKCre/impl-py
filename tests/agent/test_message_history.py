import pydantic
import pytest

from inkcre_core.business.agent import InMemoryThreadPersistenceBackend, ThreadState
from inkcre_core.schemas.ai import validate_message_history


async def test_only_thread_snapshots_can_end_with_a_pending_call():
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
  backend = InMemoryThreadPersistenceBackend()
  tid, state = await backend.create(snapshot(pending))
  with pytest.raises(ValueError, match="adjacent ToolResultMessage"):
    validate_message_history(state.messages)
  assert not (await backend.discard_trailing_incomplete_tool_calls(tid)).messages

  tid, complete = await backend.create(snapshot(pending, result))
  assert complete.messages == validate_message_history([pending, result])
  await backend.set_leaf(tid, complete.entries[0].id)
  resumed = await backend.discard_trailing_incomplete_tool_calls(tid)
  assert not resumed.messages
  assert (await backend.set_leaf(tid, complete.leaf_id)).messages == complete.messages

  with pytest.raises(pydantic.ValidationError, match="must be unique"):
    snapshot({"type": "assistant", "tool_calls": [call, call]})
  with pytest.raises(pydantic.ValidationError, match="adjacent ToolResultMessage"):
    snapshot(pending, pending)
  with pytest.raises(pydantic.ValidationError, match="exactly cover"):
    snapshot(
      pending, {"type": "tool_result", "results": [{"tool_call_id": "b", "content": 0}]}
    )
