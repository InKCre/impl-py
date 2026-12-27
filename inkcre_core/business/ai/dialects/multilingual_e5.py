"""Opt-in CPU Peer for intfloat/multilingual-e5-small, with no network fallback."""

import asyncio
import re
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from typing import Annotated

import numpy as np
import pydantic

from inkcre_core.schemas.ai import AICapabilityType
from inkcre_core.schemas.info_base.main import Vector
from ..contracts import (
  AIDialectAdapter,
  AIInputUnavailableError,
  EmbeddingPurpose,
  EmbeddingRequest,
)
from ..main import AIManager

DIALECT = "local.multilingual-e5-small.v1"
MODEL = "intfloat/multilingual-e5-small"


class _Config(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  # Independent, non-sensitive example queries supplied by the operator.
  han_query_baseline: tuple[
    Annotated[str, pydantic.Field(min_length=1, max_length=256)], ...
  ] = pydantic.Field(default=(), max_length=64)


def register_multilingual_e5(directory: Path) -> None:
  """Register local weights supplied by the operator, never a database path."""
  ort = import_module("onnxruntime")
  tokenizer = import_module("tokenizers").Tokenizer.from_file(
    str(directory / "tokenizer.json")
  )
  tokenizer.enable_truncation(max_length=512)
  tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
  options = ort.SessionOptions()
  options.intra_op_num_threads = 3
  session = ort.InferenceSession(
    str(directory / "model.onnx"), sess_options=options, providers=["CPUExecutionProvider"]
  )
  fields = {entry.name for entry in session.get_inputs()}

  def encode(inputs: tuple[str, ...], purpose: EmbeddingPurpose) -> tuple[Vector, ...]:
    prefix = "query: " if purpose == "query" else "passage: "
    # Bound the padded tensor even when callers request a large maintenance batch.
    if len(inputs) > 16:
      return tuple(
        v for i in range(0, len(inputs), 16) for v in encode(inputs[i : i + 16], purpose)
      )
    tokens = tokenizer.encode_batch([prefix + item for item in inputs])
    mask = np.asarray([row.attention_mask for row in tokens], dtype=np.int64)
    arrays = {
      "input_ids": np.asarray([row.ids for row in tokens], dtype=np.int64),
      "attention_mask": mask,
      "token_type_ids": np.asarray([row.type_ids for row in tokens], dtype=np.int64),
    }
    states = session.run(None, {key: arrays[key] for key in fields})[0]
    weights = mask[:, :, None].astype(np.float32)
    pooled = (states * weights).sum(axis=1) / weights.sum(axis=1)
    normalized = pooled / np.linalg.norm(pooled, axis=1, keepdims=True)
    return tuple(tuple(row) for row in normalized.tolist())

  @lru_cache(maxsize=2)
  def center(samples: tuple[str, ...]):
    return np.mean(encode(samples, "query"), axis=0)

  def project(
    inputs: tuple[str, ...], purpose: EmbeddingPurpose, baseline: tuple[str, ...]
  ):
    vectors = encode(inputs, purpose)
    if purpose != "query" or not baseline:
      return vectors
    result = []
    for text, vector in zip(inputs, vectors, strict=True):
      if re.search(r"[\u4e00-\u9fff]", text):
        residual = np.asarray(vector) - center(baseline)
        length = np.linalg.norm(residual)
        if length > 1e-6:
          vector = tuple((residual / length).tolist())
      result.append(vector)
    return tuple(result)

  @AIManager.register_dialect(DIALECT, config_model=_Config)
  class LocalE5(AIDialectAdapter):
    supported_input_modalities: dict[AICapabilityType, frozenset[str]] = {
      "embedding": frozenset({"text"})
    }

    def prepare_embedding(
      self,
      config: pydantic.BaseModel,
      model: str,
      inputs: tuple[str, ...],
      dimensions: int,
      purpose: EmbeddingPurpose,
    ) -> EmbeddingRequest:
      if model != MODEL or dimensions != 384:
        raise AIInputUnavailableError("Expected multilingual-e5-small with 384 dimensions")

      settings = _Config.model_validate(config)

      async def send():
        return await asyncio.to_thread(
          project, inputs, purpose, settings.han_query_baseline
        ), None

      return EmbeddingRequest(send)
