import math
import typing
from collections.abc import Sequence
from dataclasses import dataclass

import pydantic
from opentelemetry.trace import SpanKind

from inkcre_core.libs.obsrv.telemetry import operation
from inkcre_core.persistence.ai.uow import ai_read_uow, ai_uow
from inkcre_core.schemas.ai import (
  AICapabilityType,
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
from .telemetry import model_attributes

AdapterT = typing.TypeVar("AdapterT", bound=type[AIDialectAdapter])


@dataclass(frozen=True)
class _DialectRegistration:
  adapter: AIDialectAdapter
  adapter_type: type[AIDialectAdapter]
  config_model: type[pydantic.BaseModel]


@dataclass(frozen=True)
class _ExecutionTarget:
  model: AIModelModel
  provider: AIProviderModel
  adapter: AIDialectAdapter
  config: pydantic.BaseModel


class AIManager:
  """Sole domain manager for AI dialects, shared facts and execution."""

  _DIALECTS: dict[AIDialectID, _DialectRegistration] = {}

  @classmethod
  async def get_model(cls, model_id: AIModelID) -> AIModelModel | None:
    """Read a model without requiring its provider/dialect to execute here."""
    async with ai_uow() as models:
      return await models.get_model(model_id)

  @classmethod
  async def list_models(
    cls, *, limit: int | None = None, cursor: int | None = None
  ) -> tuple[list[AIModelModel], int | None]:
    async with ai_uow() as models:
      return await models.list_models(limit=limit, cursor=cursor)

  @classmethod
  def register_dialect(
    cls,
    dialect_id: AIDialectID,
    *,
    config_model: type[pydantic.BaseModel],
  ) -> typing.Callable[[AdapterT], AdapterT]:
    """Bind one adapter class to an exact ID and return it unchanged."""

    def decorator(adapter_type: AdapterT) -> AdapterT:
      existing = cls._DIALECTS.get(dialect_id)
      if existing is not None:
        if existing.adapter_type is adapter_type and existing.config_model is config_model:
          return adapter_type
        raise DuplicateAIDialectRegistrationError(
          f"AI dialect {dialect_id!r} is already registered by "
          f"{existing.adapter_type.__qualname__}"
        )
      cls._DIALECTS[dialect_id] = _DialectRegistration(
        adapter=adapter_type(),
        adapter_type=adapter_type,
        config_model=config_model,
      )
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
  async def _load_target_async(cls, model_id: AIModelID) -> _ExecutionTarget:
    async with ai_read_uow() as models:
      model, provider = await models.execution_records(model_id)
    return cls._execution_target(model_id, model, provider)

  @classmethod
  def _execution_target(
    cls, model_id: AIModelID, model: AIModelModel | None, provider: AIProviderModel | None
  ) -> _ExecutionTarget:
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
    registration = cls._registration(provider.dialect)
    try:
      config = registration.config_model.model_validate(provider.config)
    except pydantic.ValidationError as error:
      raise InvalidAIProviderConfigError(
        f"AI provider {provider.id} does not satisfy dialect {provider.dialect!r}"
      ) from error
    return _ExecutionTarget(model, provider, registration.adapter, config)

  @staticmethod
  def _capability(
    model: AIModelModel,
    capability_type: AICapabilityType,
  ) -> AIModelCapability:
    capability = next(
      (item for item in model.capabilities if item.type == capability_type),
      None,
    )
    if capability is None:
      raise AICapabilityUnavailableError(
        f"AI model {model.id} does not declare {capability_type!r}"
      )
    return capability

  @staticmethod
  def _require_modalities(
    model: AIModelModel,
    capability: AIModelCapability,
    *,
    input_: str,
    output: str,
  ) -> None:
    if (
      input_ not in capability.input_modalities
      or output not in capability.output_modalities
    ):
      raise AICapabilityUnavailableError(
        f"AI model {model.id} {capability.type!r} does not support {input_!r} -> {output!r}"
      )

  @classmethod
  def _require_text_output(
    cls, target: _ExecutionTarget, capability: AIModelCapability, input_: str
  ) -> None:
    cls._require_modalities(target.model, capability, input_=input_, output="text")
    if not target.adapter.supports_input_modality(capability.type, input_):
      raise AIInputUnavailableError(
        f"AI dialect {target.provider.dialect!r} cannot convey "
        f"{capability.type} modality {input_!r}"
      )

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
      capability = cls._capability(target.model, requirement.capability)
    except (
      AIModelNotFoundError,
      AIModelDisabledError,
      AIProviderNotFoundError,
      AIProviderDisabledError,
      UnknownAIDialectError,
      InvalidAIProviderConfigError,
      AICapabilityUnavailableError,
    ):
      return False
    if requirement.capability == "embedding" and target.adapter.embedding_mode == "manual":
      return False
    requested_inputs = requirement.input_modalities
    requested_outputs = requirement.output_modalities
    requested_features = requirement.features
    if not requested_inputs <= set(capability.input_modalities):
      return False
    if not requested_outputs <= set(capability.output_modalities):
      return False
    if not requested_features <= set(capability.features):
      return False
    if any(
      not target.adapter.supports_input_modality(requirement.capability, modality)
      for modality in requested_inputs
    ):
      return False
    if any(
      not target.adapter.supports_feature(requirement.capability, feature)
      for feature in requested_features
    ):
      return False
    return requirement.tool_choice is None or target.adapter.supports_tool_choice(
      requirement.tool_choice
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
    with operation(
      "ai.embed_media",
      kind=SpanKind.CLIENT,
      attributes={
        "gen_ai.operation.name": "embeddings",
        "inkcre.ai.model.id": model,
        "inkcre.ai.purpose": purpose,
        "inkcre.ai.inputs": 1,
      },
    ) as observation:
      if not (text or image):
        raise AIInputUnavailableError("Missing media embedding input")
      target = await cls._load_target_async(model)
      observation.attributes.update(
        model_attributes(
          target.model.native_model_id, target.provider.dialect, target.model.provider
        )
      )
      capability = cls._capability(target.model, "embedding")
      for modality, value in (("text", text), ("image", image)):
        if value:
          cls._require_modalities(
            target.model, capability, input_=modality, output="vector"
          )
      if target.adapter.embedding_mode == "query" and purpose != "query":
        raise AIInputUnavailableError("This Peer can embed queries only")
      request = target.adapter.prepare_media_embedding(
        target.config, target.model.native_model_id, text, image, dimensions
      )
      reservation = await reserve(
        request.tariff, purpose, 1, provider=target.model.provider
      )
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
    with operation(
      "ai.embed",
      kind=SpanKind.CLIENT,
      attributes={
        "gen_ai.operation.name": "embeddings",
        "inkcre.ai.purpose": purpose,
        "inkcre.ai.inputs": len(inputs),
        "inkcre.ai.model.id": model,
        "inkcre.ai.usage.input.source": "unavailable",
        "inkcre.ai.usage.output.source": "unavailable",
      },
    ) as observation:
      if not inputs:
        raise ValueError("embedding inputs must not be empty")
      if dimensions <= 0:
        raise ValueError("embedding dimensions must be positive")
      target = (
        await cls._load_target_async(model)
        if records is None
        else cls._execution_target(model, *records)
      )
      observation.attributes.update(
        model_attributes(
          target.model.native_model_id, target.provider.dialect, target.model.provider
        )
      )
      capability = cls._capability(target.model, "embedding")
      cls._require_modalities(
        target.model,
        capability,
        input_="text",
        output="vector",
      )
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
          observation.attributes["inkcre.ai.reserved_nusd"] = reservation.ceiling
        # No retries or refunds on ambiguous outcomes (including cancellation).
        try:
          vectors, tokens = await request.send()
        except AIRequestDeclined:
          if reservation is not None:
            await release(reservation)
            observation.attributes["inkcre.ai.released_nusd"] = reservation.ceiling
          raise
        if reservation is not None:
          if tokens is None:
            raise AIOutputContractError("Missing metered embedding receipt")
          await settle(reservation, tokens)
          observation.attributes["inkcre.ai.settled_nusd"] = reservation.tariff.input_cost(
            tokens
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
          if not vector or not all(math.isfinite(value) for value in vector):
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
    """Execute one provider-neutral chat call."""
    with operation(
      "ai.chat",
      kind=SpanKind.CLIENT,
      attributes={
        "gen_ai.operation.name": "chat",
        "inkcre.ai.model.id": model,
        "inkcre.ai.usage.input.source": "unavailable",
        "inkcre.ai.usage.output.source": "unavailable",
      },
    ) as observation:
      history = validate_message_history(messages)
      target = await cls._load_target_async(model)
      observation.attributes.update(
        model_attributes(
          target.model.native_model_id, target.provider.dialect, target.model.provider
        )
      )
      capability = cls._capability(target.model, "chat")
      input_modalities = {"text"} | {
        part.type
        for message in history
        if message.type == "user"
        for part in message.content
      }
      for modality in sorted(input_modalities):
        cls._require_text_output(target, capability, modality)

      tool_ids = tuple(tool.id for tool in tools)
      if len(tool_ids) != len(set(tool_ids)):
        raise ValueError("Tool IDs must be unique")
      if (tools or tool_choice is not None) and (
        "tool_calling" not in capability.features
        or not target.adapter.supports_feature("chat", "tool_calling")
      ):
        raise AIFeatureUnavailableError(
          f"AI model {model} and dialect {target.provider.dialect!r} do not jointly "
          "support tool_calling"
        )
      if tool_choice is not None:
        if not tools:
          raise ValueError("tool_choice requires at least one Tool")
        if not target.adapter.supports_tool_choice(tool_choice):
          raise AIFeatureUnavailableError(
            f"AI dialect {target.provider.dialect!r} cannot represent tool_choice"
          )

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
    with operation(
      "ai.transcribe",
      kind=SpanKind.CLIENT,
      attributes={
        "gen_ai.operation.name": "transcription",
        "inkcre.ai.model.id": model,
        "inkcre.ai.usage.input.source": "unavailable",
        "inkcre.ai.usage.output.source": "unavailable",
      },
    ) as observation:
      if not isinstance(audio, AudioContentPart):
        raise AIInputUnavailableError("Transcription requires an AudioContentPart")
      target = await cls._load_target_async(model)
      observation.attributes.update(
        model_attributes(
          target.model.native_model_id, target.provider.dialect, target.model.provider
        )
      )
      capability = cls._capability(target.model, "transcription")
      cls._require_text_output(target, capability, "audio")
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
    with operation(
      "ai.ocr",
      kind=SpanKind.CLIENT,
      attributes={
        "gen_ai.operation.name": "ocr",
        "inkcre.ai.model.id": model,
        "inkcre.ai.usage.input.source": "unavailable",
        "inkcre.ai.usage.output.source": "unavailable",
      },
    ) as observation:
      if not isinstance(image, ImageContentPart):
        raise AIInputUnavailableError("OCR requires an ImageContentPart")
      target = await cls._load_target_async(model)
      observation.attributes.update(
        model_attributes(
          target.model.native_model_id, target.provider.dialect, target.model.provider
        )
      )
      capability = cls._capability(target.model, "ocr")
      cls._require_text_output(target, capability, "image")
      return await target.adapter.ocr(
        target.config, target.model.native_model_id, image, prompt=prompt
      )
