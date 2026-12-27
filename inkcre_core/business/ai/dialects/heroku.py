"""One explicitly scoped Heroku multilingual embedding trial."""

from collections import Counter
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import pydantic

from inkcre_core.schemas.ai import AICapabilityType
from inkcre_core.schemas.ai.cost import TokenTariff
from inkcre_core.schemas.info_base.main import Vector

from ..contracts import (
  AIDialectAdapter,
  AIInputUnavailableError,
  AIOutputContractError,
  EmbeddingPurpose,
  EmbeddingRequest,
)
from ..main import AIManager
from ..telemetry import record_response_usage

MODEL = "cohere-embed-multilingual"
# Heroku Inference, 2026-12. USD 0.10 per million input tokens, Embed v3
# accepts at most 512 tokens per string. One pool across all provider aliases.
_TARIFF = TokenTariff("heroku", MODEL + "/2026-12", 100, 512, 5_000_000_000, 30_000_000)


class _Config(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")


@dataclass(repr=False)
class _Trial:
  key: pydantic.SecretStr
  expires_at: datetime
  remaining: Counter[tuple[EmbeddingPurpose, str]]
  active: bool = True


_trial: ContextVar[_Trial | None] = ContextVar("heroku_embedding_trial", default=None)


@contextmanager
def heroku_embedding_trial(
  *,
  key: pydantic.SecretStr,
  expires_at: datetime,
  documents: Sequence[str],
  queries: Sequence[str],
) -> Generator[None]:
  """Operator-only grant. Never populate it from MCP, HTTP or provider records."""
  if not key.get_secret_value() or expires_at.tzinfo is None:
    raise ValueError("Invalid embedding trial scope")
  allowed: Counter[tuple[EmbeddingPurpose, str]] = Counter()
  allowed.update(("document", value) for value in documents)
  allowed.update(("query", value) for value in queries)
  grant = _Trial(key, expires_at, allowed)
  token = _trial.set(grant)
  try:
    yield
  finally:
    grant.active = False
    _trial.reset(token)


class _Usage(pydantic.BaseModel):
  prompt_tokens: pydantic.PositiveInt
  total_tokens: pydantic.PositiveInt


class _Item(pydantic.BaseModel):
  index: int
  embedding: list[pydantic.FiniteFloat]


class _Response(pydantic.BaseModel):
  model: str
  data: list[_Item]
  usage: _Usage


@AIManager.register_dialect("core.heroku-inference.v1", config_model=_Config)
class HerokuInferenceDialect(AIDialectAdapter):
  manual_embeddings_only = True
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
    grant = _trial.get()
    needed = Counter((purpose, value) for value in inputs)
    if (
      grant is None
      or not grant.active
      or datetime.now(UTC) >= grant.expires_at
      or model != MODEL
      or dimensions != 1024
      or purpose not in ("document", "query")
      or not 1 <= len(inputs) <= 96
      or any(not value.strip() or len(value) > 2048 for value in inputs)
      or not needed <= grant.remaining
    ):
      raise AIInputUnavailableError("Heroku embedding outside approved trial")
    grant.remaining.subtract(needed)

    async def send() -> tuple[tuple[Vector, ...], int]:
      if not grant.active or datetime.now(UTC) >= grant.expires_at:
        raise AIInputUnavailableError("Heroku trial expired")
      async with httpx.AsyncClient(
        trust_env=False, timeout=20, follow_redirects=False
      ) as client:
        response = await client.post(
          "https://us.inference.heroku.com/v1/embeddings",
          headers={"Authorization": "Bearer " + grant.key.get_secret_value()},
          json={
            "model": MODEL,
            "input": inputs,
            "input_type": "search_query" if purpose == "query" else "search_document",
            "encoding_format": "raw",
            "embedding_type": "float",
          },
        )
      if not response.is_success:
        raise AIOutputContractError(f"Heroku embedding HTTP {response.status_code}")
      try:
        result = _Response.model_validate_json(response.content, strict=True)
      except pydantic.ValidationError:
        raise AIOutputContractError("Invalid Heroku embedding response") from None
      if (
        result.model != MODEL
        or result.usage.prompt_tokens != result.usage.total_tokens
        or sorted(item.index for item in result.data) != list(range(len(inputs)))
      ):
        raise AIOutputContractError("Inconsistent Heroku embedding receipt")
      record_response_usage("embeddings", result.usage)
      vectors = tuple(
        tuple(item.embedding) for item in sorted(result.data, key=lambda item: item.index)
      )
      return vectors, result.usage.prompt_tokens

    return EmbeddingRequest(send, _TARIFF)
