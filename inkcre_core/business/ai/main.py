import math
import typing
from collections.abc import Sequence
from dataclasses import dataclass

import pydantic

from inkcre_core.configuration import input_model
from inkcre_core.libs.obsrv.telemetry import Operation
from inkcre_core.persistence.ai.uow import ai_read_uow
from inkcre_core.schemas.ai import (
  AIDialectID,
  AIModelCapability,
  AIModelID,
  AIModelModel,
  AIProviderModel,
  AssistantMessage,
  FunctionTool,
  ImageContentPart,
  Message,
  OCRResult,
  AudioContentPart,
  ToolChoice,
  TranscriptionResult,
  validate_message_history,
)
from inkcre_core.schemas.info_base.main import Vector

from . import requirements
from .budget import release, reserve, settle
from .contracts import (
  AIRequestDeclined,
  EmbeddingPurpose,
  AICapabilityUnavailableError,
  AIDialectAdapter,
  AIExecutionRequirement,
  AIFeatureUnavailableError,
  AIInputUnavailableError,
  AIModelDisabledError,
  AIModelNotFoundError,
  AIOutputContractError,
  AIProviderDisabledError,
  AIProviderNotFoundError,
  DuplicateAIDialectRegistrationError,
  InvalidAIProviderConfigError,
  UnknownAIDialectError,
)
from .segmentation import passages
from .telemetry import model_attributes, model_operation

AdapterT = typing.TypeVar("AdapterT", bound=AIDialectAdapter)


@dataclass(frozen=True)
class _DialectRegistration[Config: pydantic.BaseModel]:
  adapter: AIDialectAdapter[Config]
  config_model: type[Config]

  def bind(
    self, model: AIModelModel, provider: AIProviderModel
  ) -> "_ExecutionTarget[Config]":
    try:
      config = self.config_model.model_validate(provider.config)
    except pydantic.ValidationError as error:
      raise InvalidAIProviderConfigError(
        f"AI provider {provider.id} does not satisfy dialect {provider.dialect!r}"
      ) from error
    return _ExecutionTarget(model, provider, self.adapter, config)


@dataclass(frozen=True)
class _ExecutionTarget[Config: pydantic.BaseModel]:
  model: AIModelModel
  provider: AIProviderModel
  adapter: AIDialectAdapter[Config]
  config: Config

  def require_modalities(
    self, request: AIExecutionRequirement, *, check_adapter: bool = True
  ) -> AIModelCapability:
    model = self.model
    capability = next(
      (item for item in model.capabilities if item.type == request.capability), None
    )
    if capability is None:
      raise AICapabilityUnavailableError(
        f"AI model {model.id} does not declare {request.capability!r}"
      )
    missing = request.output_modalities.difference(capability.output_modalities)
    if missing:
      raise AICapabilityUnavailableError(
        f"AI model {model.id} {capability.type!r} lacks output modalities {sorted(missing)}"
      )
    for modality in sorted(request.input_modalities):
      if modality not in capability.input_modalities:
        raise AICapabilityUnavailableError(
          f"AI model {model.id} {capability.type!r} does not support {modality!r} input"
        )
      if check_adapter and not self.adapter.supports_input_modality(
        capability.type, modality
      ):
        raise AIInputUnavailableError(
          f"AI dialect {self.provider.dialect!r} cannot convey "
          f"{capability.type} modality {modality!r}"
        )
    return capability

  def require_features(
    self, capability: AIModelCapability, features: frozenset[str]
  ) -> None:
    for feature in features:
      if feature not in capability.features or not self.adapter.supports_feature(
        capability.type, feature
      ):
        raise AIFeatureUnavailableError(
          f"AI model {self.model.id} and dialect {self.provider.dialect!r} do not jointly "
          f"support {feature}"
        )

  def require_tool_choice(self, choice: ToolChoice | None) -> None:
    if choice is not None and not self.adapter.supports_tool_choice(choice):
      raise AIFeatureUnavailableError(
        f"AI dialect {self.provider.dialect!r} cannot represent tool_choice"
      )


class AIManager:
  """Sole domain manager for AI dialects, shared facts and execution."""

  _DIALECTS: dict[AIDialectID, _DialectRegistration] = {}

  @classmethod
  async def get_model(cls, model_id: AIModelID) -> AIModelModel | None:
    """Read a model without requiring its provider/dialect to execute here."""
    async with ai_read_uow() as models:
      return await models.get_model(model_id)

  @classmethod
  async def list_models(
    cls, *, limit: int | None = None, cursor: int | None = None
  ) -> tuple[list[AIModelModel], int | None]:
    async with ai_read_uow() as models:
      return await models.list_models(limit=limit, cursor=cursor)

  @classmethod
  def register_dialect(
    cls,
    dialect_id: AIDialectID,
    *,
    config_model: type[pydantic.BaseModel] | None = None,
  ) -> typing.Callable[[type[AdapterT]], type[AdapterT]]:
    """Bind one adapter class to an exact ID and return it unchanged."""

    def decorator(adapter_type: type[AdapterT]) -> type[AdapterT]:
      model = input_model(adapter_type, AIDialectAdapter, config_model)
      existing = cls._DIALECTS.get(dialect_id)
      if existing is not None:
        if type(existing.adapter) is adapter_type and existing.config_model is model:
          return adapter_type
        raise DuplicateAIDialectRegistrationError(
          f"AI dialect {dialect_id!r} is already registered by "
          f"{type(existing.adapter).__qualname__}"
        )
      cls._DIALECTS[dialect_id] = _DialectRegistration(adapter_type(), model)
      return adapter_type

    return decorator

  @classmethod
  def _registration(cls, dialect_id: AIDialectID) -> _DialectRegistration:
    try:
      return cls._DIALECTS[dialect_id]
    except KeyError as error:
      raise UnknownAIDialectError(
        f"No local adapter implements AI dialect {dialect_id!r}"
      ) from error

  @classmethod
  async def _load_target_async(
    cls,
    model_id: AIModelID,
    observation: Operation | None = None,
    *,
    records: tuple[AIModelModel | None, AIProviderModel | None] | None = None,
  ) -> _ExecutionTarget:
    if records is None:
      async with ai_read_uow() as models:
        records = await models.execution_records(model_id)
    model, provider = records
    if model is None:
      raise AIModelNotFoundError(f"AI model {model_id} does not exist")
    if not model.enabled:
      raise AIModelDisabledError(f"AI model {model_id} is disabled")
    if provider is None:
      raise AIProviderNotFoundError(
        f"AI model {model_id} references missing provider {model.provider}"
      )
    if not provider.enabled:
      raise AIProviderDisabledError(f"AI provider {provider.id} is disabled")
    target = cls._registration(provider.dialect).bind(model, provider)
    if observation is not None:
      observation.set_attributes(
        model_attributes(model.native_model_id, provider.dialect, model.provider),
      )
    return target

  @classmethod
  def embedding_mode(
    cls, provider: AIProviderModel | None
  ) -> typing.Literal["standard", "manual", "query"]:
    registration = cls._DIALECTS.get(provider.dialect) if provider else None
    return registration.adapter.embedding_mode if registration else "standard"

  @classmethod
  def embedding_limits(cls, provider: AIProviderModel) -> tuple[int | None, int | None]:
    adapter = cls._registration(provider.dialect).adapter
    return adapter.max_input_bytes, adapter.max_batch_size

  @classmethod
  async def can_execute(
    cls,
    model: AIModelID,
    requirement: AIExecutionRequirement,
  ) -> bool:
    """Return static peer-local eligibility without probing a remote provider."""
    try:
      target = await cls._load_target_async(model)
      capability = target.require_modalities(requirement)
      target.require_features(capability, requirement.features)
      target.require_tool_choice(requirement.tool_choice)
    except (
      AIModelNotFoundError,
      AIModelDisabledError,
      AIProviderNotFoundError,
      AIProviderDisabledError,
      UnknownAIDialectError,
      InvalidAIProviderConfigError,
      AICapabilityUnavailableError,
      AIInputUnavailableError,
      AIFeatureUnavailableError,
    ):
      return False
    return (
      requirement.capability != "embedding" or target.adapter.embedding_mode != "manual"
    )

  @classmethod
  async def embed_media(
    cls,
    model: AIModelID,
    *,
    text: str | None,
    image: bytes | None,
    dimensions: int,
    purpose: EmbeddingPurpose,
  ) -> Vector:
    """One item, one vector, one metered request even for a fused query."""
    if not (text or image):
      raise AIInputUnavailableError("Missing media embedding input")
    target = await cls._load_target_async(model)
    inputs = frozenset(name for name, value in (("text", text), ("image", image)) if value)
    target.require_modalities(
      AIExecutionRequirement("embedding", inputs, frozenset({"vector"}))
    )
    if target.adapter.embedding_mode == "query" and purpose != "query":
      raise AIInputUnavailableError("This Peer can embed queries only")
    request = target.adapter.prepare_media_embedding(
      target.config, target.model.native_model_id, text, image, dimensions
    )
    reservation = await reserve(request.tariff, purpose, 1, provider=target.model.provider)
    try:
      vector, tokens, visual = await request.send()
    except AIRequestDeclined:
      await release(reservation)
      raise
    await settle(reservation, tokens, visual)
    if (
      len(vector) != dimensions
      or not any(vector)
      or not all(math.isfinite(v) for v in vector)
    ):
      raise AIOutputContractError("Invalid media embedding vector")
    return vector

  @classmethod
  async def embed(
    cls,
    model: AIModelID,
    inputs: Sequence[str],
    dimensions: int,
    *,
    purpose: EmbeddingPurpose = "document",
    records: tuple[AIModelModel | None, AIProviderModel | None] | None = None,
  ) -> tuple[Vector, ...]:
    """Embed one ordered non-empty text batch through the selected model."""
    with model_operation(model, "embedding") as observation:
      if not inputs:
        raise ValueError("embedding inputs must not be empty")
      if dimensions <= 0:
        raise ValueError("embedding dimensions must be positive")
      target = await cls._load_target_async(model, observation, records=records)
      # Existing embedding adapters can execute without advertising text input.
      target.require_modalities(requirements.EMBEDDING, check_adapter=False)
      if target.adapter.embedding_mode == "query" and purpose != "query":
        raise AIInputUnavailableError("This Peer can embed queries only")
      limit = target.adapter.max_input_bytes
      groups = [
        [p.text for p in passages(value, limit)] if limit is not None else [value]
        for value in inputs
      ]
      if not all(groups):
        raise AIInputUnavailableError("Embedding input is empty")
      texts = tuple(part for group in groups for part in group)
      batch_size = target.adapter.max_batch_size or len(texts)
      results: list[Vector] = []
      for offset in range(0, len(texts), batch_size):
        batch = texts[offset : offset + batch_size]
        request = target.adapter.prepare_embedding(
          target.config,
          target.model.native_model_id,
          batch,
          dimensions,
          purpose,
        )
        reservation = None
        if request.tariff is not None:
          reservation = await reserve(
            request.tariff, purpose, len(batch), provider=target.model.provider
          )
          observation.set_attribute("inkcre.ai.reserved_nusd", reservation.ceiling)
        # No retries or refunds on ambiguous outcomes (including cancellation).
        try:
          vectors, tokens = await request.send()
        except AIRequestDeclined:
          if reservation is not None:
            await release(reservation)
            observation.set_attribute("inkcre.ai.released_nusd", reservation.ceiling)
          raise
        if reservation is not None:
          if tokens is None:
            raise AIOutputContractError("Missing metered embedding receipt")
          await settle(reservation, tokens)
          observation.set_attribute(
            "inkcre.ai.settled_nusd", reservation.tariff.input_cost(tokens)
          )
        if len(vectors) != len(batch):
          raise AIOutputContractError(
            f"Embedding result count {len(vectors)} does not match input count {len(batch)}"
          )
        for vector in vectors:
          if len(vector) != dimensions:
            raise AIOutputContractError(
              f"Embedding dimension {len(vector)} does not match requested {dimensions}"
            )
          if not all(math.isfinite(value) for value in vector):
            raise AIOutputContractError("Embedding vectors must be finite and non-empty")
          if not any(value != 0 for value in vector):
            raise AIOutputContractError("Embedding vectors must be non-zero")
        results.extend(vectors)
      if len(texts) == len(inputs):
        return tuple(results)
      # Callers requesting a single vector (e.g. a program projection) retain
      # their one-to-one contract. Passage search supplies separate inputs.
      merged: list[Vector] = []
      at = 0
      for group in groups:
        values = results[at : at + len(group)]
        at += len(group)
        if len(values) == 1:
          merged.append(values[0])
          continue
        mean = tuple(math.fsum(axis) / len(group) for axis in zip(*values))
        norm = math.hypot(*mean)
        if not norm:
          raise AIOutputContractError("Cannot combine opposing embeddings")
        merged.append(tuple(item / norm for item in mean))
      return tuple(merged)

  @classmethod
  async def chat(
    cls,
    model: AIModelID,
    messages: Sequence[Message],
    tools: Sequence[FunctionTool] = (),
    tool_choice: ToolChoice | None = None,
  ) -> AssistantMessage:
    """Execute one provider-neutral chat model call without owning history."""
    with model_operation(model, "chat") as observation:
      history = validate_message_history(messages)
      target = await cls._load_target_async(model, observation)
      modalities = {
        part.type
        for message in history
        if message.type == "user"
        for part in message.content
      }
      request = requirements.chat(
        *modalities, has_tools=bool(tools), tool_choice=tool_choice
      )
      capability = target.require_modalities(request)
      if len({tool.id for tool in tools}) != len(tools):
        raise ValueError("Tool IDs must be unique")
      target.require_features(capability, request.features)
      if tool_choice is not None and not tools:
        raise ValueError("tool_choice requires at least one Tool")
      target.require_tool_choice(tool_choice)

      return await target.adapter.chat(
        target.config,
        target.model.native_model_id,
        history,
        tuple(tools),
        tool_choice,
      )

  @classmethod
  async def transcribe(
    cls,
    model: AIModelID,
    audio: AudioContentPart,
    *,
    language: str | None = None,
    prompt: str | None = None,
  ) -> TranscriptionResult:
    """Recognize speech through the exact configured model."""
    with model_operation(model, "transcription") as observation:
      if not isinstance(audio, AudioContentPart):
        raise AIInputUnavailableError("Transcription requires an AudioContentPart")
      target = await cls._load_target_async(model, observation)
      target.require_modalities(requirements.TRANSCRIPTION)
      return await target.adapter.transcribe(
        target.config, target.model.native_model_id, audio, language=language, prompt=prompt
      )

  @classmethod
  async def ocr(
    cls,
    model: AIModelID,
    image: ImageContentPart,
    *,
    prompt: str | None = None,
  ) -> OCRResult:
    """Recognize visible text through the exact configured model."""
    with model_operation(model, "ocr") as observation:
      if not isinstance(image, ImageContentPart):
        raise AIInputUnavailableError("OCR requires an ImageContentPart")
      target = await cls._load_target_async(model, observation)
      target.require_modalities(requirements.OCR)
      return await target.adapter.ocr(
        target.config, target.model.native_model_id, image, prompt=prompt
      )
