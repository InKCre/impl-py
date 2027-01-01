"""DashScope native multimodal endpoint. Each request represents one item."""

import base64
import os
from decimal import Decimal

import httpx
import pydantic

from inkcre_core.libs.obsrv.failure import UpstreamResponse
from inkcre_core.schemas.ai import AICapabilityType
from inkcre_core.schemas.ai.cost import TokenTariff

from ..contracts import (
  AIContentRejected,
  AIDialectAdapter,
  AIInputUnavailableError,
  AIOutputContractError,
  AIRateLimited,
  AIRequestDeclined,
  MediaEmbeddingRequest,
)
from ..main import AIManager

_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
_REJECTIONS = frozenset(
  {
    "datainspectionfailed",
    "inputdatainspectionfailed",
    "outputdatainspectionfailed",
    "inappropriate_content",
    "contentfilter",
    "content_filter",
  }
)


class DashScopeMediaConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")
  api_key: pydantic.SecretStr = pydantic.Field(
    default_factory=lambda: pydantic.SecretStr(os.getenv("DASHSCOPE_API_KEY", "")),
    min_length=1,
    validate_default=True,
  )
  monthly_budget_cny: Decimal = pydantic.Field(
    ge=Decimal(0), max_digits=16, decimal_places=9
  )


@AIManager.register_dialect(
  "core.dashscope-multimodal.v1", config_model=DashScopeMediaConfig
)
class DashScopeMediaDialect(AIDialectAdapter):
  supported_input_modalities: dict[AICapabilityType, frozenset[str]] = {
    "embedding": frozenset({"text", "image"})
  }

  def prepare_media_embedding(
    self,
    config: pydantic.BaseModel,
    model: str,
    text: str | None,
    image: bytes | None,
    dimensions: int,
  ) -> MediaEmbeddingRequest:
    if not isinstance(config, DashScopeMediaConfig) or model != "qwen3-vl-embedding":
      raise AIInputUnavailableError("Unpriced DashScope model")
    if dimensions not in (256, 512, 768, 1024, 1536, 2048, 2560):
      raise AIInputUnavailableError("Unsupported Qwen3-VL embedding dimension")
    parts = []
    if text:
      parts.append({"text": text})
    if image:
      # The server normalizes all image inputs to RGB JPEG before dispatch.
      parts.append(
        {"image": "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii")}
      )
    body = {
      "model": model,
      "input": {"contents": parts},
      "parameters": {"dimension": dimensions, "enable_fusion": len(parts) > 1},
    }
    tariff = TokenTariff(
      account="dashscope-cn",
      version="qwen3-vl-embedding.cn.2026-12",
      currency="CNY",
      token_nano=700,
      visual_token_nano=1800 if image else 0,
      max_tokens_per_input=32000,
      monthly_nano=None,
      provider_monthly_nano=int(config.monthly_budget_cny * 10**9),
    )

    async def send():
      async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
          _ENDPOINT,
          headers={"Authorization": "Bearer " + config.api_key.get_secret_value()},
          json=body,
        )
      try:
        data = response.json()
      except ValueError:
        data = None
      if response.status_code == 429:
        retry = response.headers.get("Retry-After", "")
        raise AIRateLimited(
          min(86400, max(1, int(retry))) if retry.isdigit() and len(retry) < 9 else 60
        ) from UpstreamResponse(response)
      if isinstance(data, dict) and str(data.get("code", "")).lower() in _REJECTIONS:
        raise AIContentRejected("Provider rejected media content") from UpstreamResponse(
          response
        )
      if response.status_code in (400, 401, 403, 404, 413, 422):
        raise AIRequestDeclined(
          "DashScope declined embedding request"
        ) from UpstreamResponse(response)
      if response.status_code != 200 or not isinstance(data, dict):
        raise AIOutputContractError("Missing DashScope response") from UpstreamResponse(
          response
        )
      try:
        (item,) = data["output"]["embeddings"]
        usage = data["usage"]
        tokens = usage["input_tokens"]
        visual = usage.get("image_tokens", 0)
        values = item["embedding"]
        if (
          item["index"] != 0
          or not isinstance(values, list)
          or not all(type(v) in (int, float) for v in values)
          or type(tokens) is not int
          or tokens <= 0
          or type(visual) is not int
          or visual < 0
          or bool(image) != bool(visual)
          or usage.get("total_tokens", tokens + visual) != tokens + visual
        ):
          raise ValueError
        return tuple(float(v) for v in values), tokens, visual
      except (ValueError, TypeError, KeyError, OverflowError):
        raise AIOutputContractError(
          "Invalid DashScope usage or embedding"
        ) from UpstreamResponse(response)

    return MediaEmbeddingRequest(send, tariff)
