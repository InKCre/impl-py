import typing

import pydantic


AICapabilityType: typing.TypeAlias = typing.Literal[
  "embedding", "chat", "transcription", "ocr"
]
AIModality: typing.TypeAlias = str
AIFeature: typing.TypeAlias = str


def _canonical_string_set(value: object) -> tuple[str, ...]:
  if not isinstance(value, (list, tuple, set, frozenset)):
    raise ValueError("value must be an array of strings")
  items = tuple(value)
  if not all(isinstance(item, str) and item for item in items):
    raise ValueError("values must be non-empty strings")
  if len(items) != len(set(items)):
    raise ValueError("duplicate values are not allowed")
  return tuple(sorted(items))


class AICapability(pydantic.BaseModel):
  """Fields shared by every typed capability declaration."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: AICapabilityType
  input_modalities: tuple[AIModality, ...]
  output_modalities: tuple[AIModality, ...]
  features: tuple[AIFeature, ...] = ()

  _normalize_sets = pydantic.field_validator(
    "input_modalities", "output_modalities", "features", mode="before"
  )(_canonical_string_set)


class EmbeddingCapability(AICapability):
  type: typing.Literal["embedding"] = "embedding"


class ChatCapability(AICapability):
  type: typing.Literal["chat"] = "chat"
  context_window_tokens: int | None = pydantic.Field(default=None, ge=1_024)


class TranscriptionCapability(AICapability):
  type: typing.Literal["transcription"] = "transcription"


class OCRCapability(AICapability):
  type: typing.Literal["ocr"] = "ocr"


AIModelCapability: typing.TypeAlias = typing.Annotated[
  EmbeddingCapability | ChatCapability | TranscriptionCapability | OCRCapability,
  pydantic.Field(discriminator="type"),
]

CAPABILITIES_ADAPTER = pydantic.TypeAdapter(tuple[AIModelCapability, ...])


def normalize_capabilities(value: object) -> tuple[AIModelCapability, ...]:
  """Validate and canonically order one declaration per capability type."""
  return order_capabilities(CAPABILITIES_ADAPTER.validate_python(value))


def order_capabilities(
  capabilities: tuple[AIModelCapability, ...],
) -> tuple[AIModelCapability, ...]:
  types = tuple(capability.type for capability in capabilities)
  if len(types) != len(set(types)):
    raise ValueError("duplicate AI capability types are not allowed")
  return tuple(sorted(capabilities, key=lambda capability: capability.type))
