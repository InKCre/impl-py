"""Media fixtures written and read through real storage and Jobs."""

from inkcre_core.business.organization import SUBMIT_GRAPH_TOOL
from inkcre_core.schemas.ai import AIModelModel, AssistantMessage, ChatCapability, ToolCall
from inkcre_core.schemas.info_base.block import BlockModel
from tests.database import TestSession, read_relations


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
  with TestSession.begin() as db:
    model = db.get(AIModelModel, model_id)
    assert model is not None
    model.capabilities = (TEXT_CHAT,)


def children(block: int, role: str) -> tuple[BlockModel, ...]:
  """Read persisted children in creation order, including versioned media edges."""
  with TestSession() as db:
    edges = read_relations(block, include_in=False, db_session=db)
    return tuple(
      child
      for edge in sorted(edges, key=lambda e: e.id or 0)
      if (
        edge.content == role
        or (
          role in {"subtitle", "text", "transcript"} and edge.content.startswith(f"{role}:")
        )
      )
      and (child := db.get(BlockModel, edge.to_block_id)) is not None
      and (role != "subtitle" or child.resolver == "core.text.v1")
    )
