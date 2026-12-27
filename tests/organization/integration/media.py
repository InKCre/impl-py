"""Media fixtures written and read through real storage and Jobs."""

from inkcre_core.business.organization import SUBMIT_GRAPH_TOOL
from inkcre_core.schemas.ai import AIModelModel, AssistantMessage, ChatCapability, ToolCall
from tests.database import TestSession


TEXT_CHAT = ChatCapability(
  input_modalities=("text",),
  output_modalities=("text",),
  features=("tool_calling",),
)


def save_interpretation(block: int, text: str) -> AssistantMessage:
  graph = {
    "blocks": [{"id": -1, "resolver": "core.text.v1", "content": text}],
    "relations": [{"from_block_id": block, "to_block_id": -1, "content": "interpretation"}],
  }
  return AssistantMessage(
    tool_calls=(
      ToolCall(id=f"interpret-{block}", tool=SUBMIT_GRAPH_TOOL, arguments={"graph": graph}),
    )
  )


def use_text_only_model(model_id: int) -> None:
  with TestSession() as db, db.begin():
    model = db.get(AIModelModel, model_id)
    assert model is not None
    model.capabilities = (TEXT_CHAT,)
