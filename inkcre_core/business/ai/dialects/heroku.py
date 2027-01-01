"""Heroku multilingual embeddings. The v1 dialect retains its manual trial contract."""

from collections import Counter
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import os
from decimal import Decimal, InvalidOperation

import httpx
import pydantic

from inkcre_core.libs.obsrv.failure import UpstreamResponse
from inkcre_core.schemas.ai import AICapabilityType
from inkcre_core.schemas.ai.cost import TokenTariff
from inkcre_core.schemas.info_base.main import Vector

from ..contracts import (
  AIDialectAdapter,
  AIInputUnavailableError,
  AIOutputContractError,
  AIRateLimited,
  AIRequestDeclined,
  EmbeddingPurpose,
  EmbeddingRequest,
)
from ..main import AIManager
from ..telemetry import record_response_usage

MODEL = "cohere-embed-multilingual"
# Heroku accepts the add-on model name but may report the underlying Bedrock ID.
_RECEIPT_MODELS = {MODEL, "cohere.embed-multilingual-v3"}
_MAX_BATCH = 96
_MAX_BYTES = 480
# Heroku Inference, 2026-12. USD 0.10 per million input tokens, Embed v3
# accepts at most 512 tokens per string. One pool across all provider aliases.
_INPUT_USD_PER_MILLION = Decimal("0.10")
_TARIFF = TokenTariff(
  account="heroku",
  version=MODEL + "/2026-12",
  token_nano=int(_INPUT_USD_PER_MILLION * 1000),
  max_tokens_per_input=512,
  monthly_nano=5_000_000_000,
  trial_nano=30_000_000,
)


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
  embedding_mode = "manual"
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
      or not 1 <= len(inputs) <= _MAX_BATCH
      or any(not value.strip() or len(value) > 2048 for value in inputs)
      or not needed <= grant.remaining
    ):
      raise AIInputUnavailableError("Heroku embedding outside approved trial")
    grant.remaining.subtract(needed)

    return _request(grant.key, inputs, purpose, _TARIFF, grant)


class _ManagedConfig(_Config):
  monthly_budget_usd: Decimal | None = pydantic.Field(
    default=None, ge=Decimal(0), le=Decimal(2**63 - 1) / 10**9, decimal_places=9
  )

  @pydantic.model_validator(mode="after")
  def configured(self):
    _deployment(self.monthly_budget_usd)
    return self


def _deployment(provider_budget: Decimal | None) -> tuple[pydantic.SecretStr, TokenTariff]:
  key = os.getenv("INFERENCE_KEY") or os.getenv("EMBEDDING_KEY")
  try:
    raw = os.getenv("HEROKU_INFERENCE_MONTHLY_USD")
    budget = Decimal(raw) if raw is not None else None
  except InvalidOperation:
    raise ValueError("Invalid Heroku inference budget") from None
  if budget is not None and (
    not budget.is_finite() or not 0 <= budget <= Decimal(2**63 - 1) / 10**9
  ):
    raise ValueError("Invalid Heroku inference account limit")
  if not key or (budget is None and provider_budget is None):
    raise ValueError("Heroku inference requires a runtime key and a monthly budget")
  return pydantic.SecretStr(key), replace(
    _TARIFF,
    monthly_nano=int(budget * 10**9) if budget is not None else None,
    provider_monthly_nano=int(provider_budget * 10**9)
    if provider_budget is not None
    else None,
    trial_nano=None,
  )


@AIManager.register_dialect("core.heroku-inference.v2", config_model=_ManagedConfig)
class ManagedHerokuInferenceDialect(AIDialectAdapter):
  supported_input_modalities = HerokuInferenceDialect.supported_input_modalities
  max_batch_size = _MAX_BATCH
  # Reserve space for special tokens and use a conservative UTF-8 bound.
  max_input_bytes = _MAX_BYTES

  def prepare_embedding(
    self,
    config: pydantic.BaseModel,
    model: str,
    inputs: tuple[str, ...],
    dimensions: int,
    purpose: EmbeddingPurpose,
  ) -> EmbeddingRequest:
    if (
      model != MODEL
      or dimensions != 1024
      or purpose not in ("document", "query")
      or not 1 <= len(inputs) <= _MAX_BATCH
      or any(not x.strip() or len(x.encode()) > _MAX_BYTES for x in inputs)
    ):
      raise AIInputUnavailableError("Unsupported Heroku embedding request")
    assert isinstance(config, _ManagedConfig)
    key, tariff = _deployment(config.monthly_budget_usd)
    return _request(key, inputs, purpose, tariff)


def _request(
  key: pydantic.SecretStr,
  inputs: tuple[str, ...],
  purpose: EmbeddingPurpose,
  tariff: TokenTariff,
  grant: _Trial | None = None,
) -> EmbeddingRequest:
  async def send() -> tuple[tuple[Vector, ...], int]:
    if grant and (not grant.active or datetime.now(UTC) >= grant.expires_at):
      raise AIInputUnavailableError("Heroku trial expired")
    async with httpx.AsyncClient(
      trust_env=False, timeout=20, follow_redirects=False
    ) as client:
      response = await client.post(
        "https://us.inference.heroku.com/v1/embeddings",
        headers={"Authorization": "Bearer " + key.get_secret_value()},
        json={
          "model": MODEL,
          "input": inputs,
          "input_type": "search_query" if purpose == "query" else "search_document",
          "encoding_format": "raw",
          "embedding_type": "float",
        },
      )
    if response.status_code == 429:
      delay = response.headers.get("Retry-After", "")
      seconds = (
        int(delay) if delay.isascii() and delay.isdigit() and len(delay) < 10 else 60
      )
      raise AIRateLimited(max(seconds, 1)) from UpstreamResponse(response)
    if response.status_code in {400, 401, 403, 404, 413, 422}:
      raise AIRequestDeclined(
        f"Heroku embedding rejected (HTTP {response.status_code})"
      ) from UpstreamResponse(response)
    if not response.is_success:
      raise AIOutputContractError(
        f"Heroku embedding HTTP {response.status_code}"
      ) from UpstreamResponse(response)
    try:
      result = _Response.model_validate_json(response.content, strict=True)
    except pydantic.ValidationError:
      raise AIOutputContractError(
        "Invalid Heroku embedding response"
      ) from UpstreamResponse(response)
    if (
      result.model not in _RECEIPT_MODELS
      or result.usage.prompt_tokens != result.usage.total_tokens
      or sorted(item.index for item in result.data) != list(range(len(inputs)))
    ):
      raise AIOutputContractError(
        "Inconsistent Heroku embedding receipt"
      ) from UpstreamResponse(response)
    record_response_usage("embeddings", result.usage)
    vectors = tuple(
      tuple(item.embedding) for item in sorted(result.data, key=lambda item: item.index)
    )
    return vectors, result.usage.prompt_tokens

  return EmbeddingRequest(send, tariff)
