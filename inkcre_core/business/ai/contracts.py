from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import pydantic

from inkcre_core.schemas.ai import (
  AICapabilityType,
  AssistantMessage,
  AudioContentPart,
  FunctionTool,
  ImageContentPart,
  Message,
  OCRResult,
  ToolChoice,
  TranscriptionResult,
)
from inkcre_core.schemas.ai.cost import TokenTariff
from inkcre_core.schemas.info_base.main import Vector


@dataclass(frozen=True)
class AIExecutionRequirement:
  """Static capability shape used for peer-local execution eligibility."""

  capability: AICapabilityType
  input_modalities: frozenset[str]
  output_modalities: frozenset[str]
  features: frozenset[str] = frozenset()
  tool_choice: ToolChoice | None = None


class DuplicateAIDialectRegistrationError(ValueError):
  """Two adapter implementations claimed the same exact dialect ID."""


class UnknownAIDialectError(LookupError):
  """The current peer has no adapter for an exact persisted dialect ID."""


class AIProviderNotFoundError(LookupError):
  """A requested AI model references no provider visible to this peer."""


class AIModelNotFoundError(LookupError):
  """A requested AI model does not exist."""


class AIProviderDisabledError(RuntimeError):
  """A disabled provider rejected a new operation."""


class AIModelDisabledError(RuntimeError):
  """A disabled model rejected a new operation."""


class InvalidAIProviderConfigError(RuntimeError):
  """Persisted provider config does not satisfy its dialect contract."""


class AICapabilityUnavailableError(RuntimeError):
  """The selected provider-bound model does not declare an operation."""


class AIFeatureUnavailableError(RuntimeError):
  """Effective model/adapter support lacks a requested feature."""


class AIInputUnavailableError(RuntimeError):
  """A canonical input cannot be conveyed through the selected dialect."""


class AIRequestDeclined(RuntimeError):
  """The adapter received an explicit rejection before inference."""


class AIContentRejected(AIRequestDeclined):
  """The provider explicitly refused this content."""


class AIRateLimited(AIRequestDeclined):
  """The provider requested a pause before another physical dispatch."""

  def __init__(self, retry_after: int):
    super().__init__("AI provider rate limited this request")
    self.retry_after = retry_after


class AIOutputContractError(RuntimeError):
  """A provider response violated the canonical capability result contract."""


type EmbeddingPurpose = Literal["document", "query"]


@dataclass(frozen=True)
class EmbeddingRequest:
  """Prepare without I/O. Only AIManager dispatches the priced operation."""

  send: Callable[[], Awaitable[tuple[tuple[Vector, ...], int | None]]]
  tariff: TokenTariff | None = None


@dataclass(frozen=True)
class MediaEmbeddingRequest:
  send: Callable[[], Awaitable[tuple[Vector, int, int]]]
  tariff: TokenTariff


class AIDialectAdapter:
  """Graph-blind provider config/client construction and wire translation."""

  supported_features: dict[AICapabilityType, frozenset[str]] = {}
  supported_input_modalities: dict[AICapabilityType, frozenset[str]] = {}

  max_input_bytes: int | None = None
  max_batch_size: int | None = None
  embedding_mode: Literal["standard", "manual", "query"] = "standard"

  def prepare_media_embedding(
    self,
    config: pydantic.BaseModel,
    model: str,
    text: str | None,
    image: bytes | None,
    dimensions: int,
  ) -> MediaEmbeddingRequest:
    raise AICapabilityUnavailableError("AI dialect has no media embedding operation")

  def prepare_embedding(
    self,
    config: pydantic.BaseModel,
    model: str,
    inputs: tuple[str, ...],
    dimensions: int,
    purpose: EmbeddingPurpose,
  ) -> EmbeddingRequest:
    async def send():
      return await self.embed(config, model, inputs, dimensions), None

    return EmbeddingRequest(send)

  async def embed(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    inputs: Sequence[str],
    dimensions: int,
  ) -> tuple[Vector, ...]:
    raise AICapabilityUnavailableError("AI dialect does not implement direct embedding")

  async def chat(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    messages: Sequence[Message],
    tools: Sequence[FunctionTool],
    tool_choice: ToolChoice | None,
  ) -> AssistantMessage:
    raise AICapabilityUnavailableError("AI dialect does not implement chat")

  async def transcribe(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    audio: AudioContentPart,
    *,
    language: str | None = None,
    prompt: str | None = None,
  ) -> TranscriptionResult:
    raise AICapabilityUnavailableError("AI dialect does not implement transcription")

  async def ocr(
    self,
    config: pydantic.BaseModel,
    native_model_id: str,
    image: ImageContentPart,
    *,
    prompt: str | None = None,
  ) -> OCRResult:
    raise AICapabilityUnavailableError("AI dialect does not implement OCR")

  def supports_feature(self, capability: AICapabilityType, feature: str) -> bool:
    return feature in self.supported_features.get(capability, frozenset())

  def supports_input_modality(
    self,
    capability: AICapabilityType,
    modality: str,
  ) -> bool:
    return modality in self.supported_input_modalities.get(capability, frozenset())

  def supports_tool_choice(self, tool_choice: ToolChoice) -> bool:
    del tool_choice
    return False
