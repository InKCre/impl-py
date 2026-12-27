"""Opt-in CPU Peer for intfloat/multilingual-e5-small, with no network fallback."""

import asyncio
import re
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from threading import Lock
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


def _query_tokens(tokenizer, texts: list[str]):
  # XLM-R reserves 0/1/2/3 for BOS, padding, EOS and unknown respectively.
  sequences = [
    [0, *(piece + 1 if piece else 3 for piece in tokenizer.encode(text)[:510]), 2]
    for text in texts
  ]
  ids = np.full((len(texts), max(map(len, sequences))), 1, dtype=np.int64)
  for index, sequence in enumerate(sequences):
    ids[index, : len(sequence)] = sequence
  return ids, (ids != 1).astype(np.int64)


def register_multilingual_e5(directory: Path, *, query_only: bool = False) -> None:
  """Register trusted weights. Load them only on first use, outside the event loop."""
  lock = Lock()

  @lru_cache(maxsize=1)
  def runtime():
    ort = import_module("onnxruntime")
    options = ort.SessionOptions()
    if query_only:
      tokenizer = import_module("sentencepiece").SentencePieceProcessor(
        model_file=str(directory / "sentencepiece.bpe.model")
      )
      # Keep external tensor data file-backed instead of duplicating it on the heap.
      options.intra_op_num_threads = 1
      options.enable_cpu_mem_arena = False
      options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
      options.add_session_config_entry("session.disable_prepacking", "1")
    else:
      tokenizer = import_module("tokenizers").Tokenizer.from_file(
        str(directory / "tokenizer.json")
      )
      tokenizer.enable_truncation(max_length=512)
      tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
      options.intra_op_num_threads = 3
    session = ort.InferenceSession(
      str(directory / "model.onnx"),
      sess_options=options,
      providers=["CPUExecutionProvider"],
    )
    return tokenizer, session, {entry.name for entry in session.get_inputs()}

  def encode(inputs: tuple[str, ...], purpose: EmbeddingPurpose) -> tuple[Vector, ...]:
    prefix = "query: " if purpose == "query" else "passage: "
    # Bound temporary tensors even on a long query or during baseline calculation.
    size = 1 if query_only else 16
    if len(inputs) > size:
      return tuple(
        v
        for i in range(0, len(inputs), size)
        for v in encode(inputs[i : i + size], purpose)
      )
    tokenizer, session, fields = runtime()
    texts = [prefix + item for item in inputs]
    if query_only:
      ids, mask = _query_tokens(tokenizer, texts)
    else:
      tokens = tokenizer.encode_batch(texts)
      ids = np.asarray([row.ids for row in tokens], dtype=np.int64)
      mask = np.asarray([row.attention_mask for row in tokens], dtype=np.int64)
    arrays = {
      "input_ids": ids,
      "attention_mask": mask,
      "token_type_ids": np.zeros_like(ids),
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

  def run(inputs, purpose, baseline):
    with lock:
      return project(inputs, purpose, baseline)

  @AIManager.register_dialect(DIALECT, config_model=_Config)
  class LocalE5(AIDialectAdapter):
    embedding_mode = "query" if query_only else "standard"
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
          run, inputs, purpose, settings.han_query_baseline
        ), None

      return EmbeddingRequest(send)
