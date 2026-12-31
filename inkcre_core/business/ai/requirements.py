"""Model requirements for the operations offered by AIManager."""

from inkcre_core.schemas.ai import ToolChoice

from .contracts import AIExecutionRequirement


EMBEDDING = AIExecutionRequirement("embedding", frozenset({"text"}), frozenset({"vector"}))
MEDIA_EMBEDDING = AIExecutionRequirement(
  "embedding", frozenset({"text", "image"}), frozenset({"vector"})
)
TRANSCRIPTION = AIExecutionRequirement(
  "transcription", frozenset({"audio"}), frozenset({"text"})
)
OCR = AIExecutionRequirement("ocr", frozenset({"image"}), frozenset({"text"}))


def chat(
  *input_modalities: str,
  has_tools: bool = False,
  tool_choice: ToolChoice | None = None,
) -> AIExecutionRequirement:
  return AIExecutionRequirement(
    "chat",
    frozenset({"text", *input_modalities}),
    frozenset({"text"}),
    frozenset({"tool_calling"}) if has_tools or tool_choice is not None else frozenset(),
    tool_choice,
  )
