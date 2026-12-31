import base64
from io import BytesIO
import wave

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from extensions.twitter.model import TwitterMedia
from extensions.twitter.media_storage import _download_urls
from inkcre_core.business.ai.contracts import AIContentRejected, AIOutputContractError
from inkcre_core.business.ai.dialects.dashscope import (
  DashScopeMediaConfig,
  DashScopeMediaDialect,
)
from inkcre_core.business.media_retrieval.features import extract, picture
from inkcre_core.schemas.media_retrieval import Region
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from tests.info_base.resolver.test_video_media import _make_video


def drawing(side: int = 32) -> bytes:
  im = Image.new("RGB", (side, side), "white")
  ImageDraw.Draw(im).ellipse((3, 4, side - 4, side - 2), outline="black", width=2)
  output = BytesIO()
  im.save(output, format="PNG")
  return output.getvalue()


def test_reference_inputs_and_features():
  raw = drawing()
  sample = picture(raw)
  assert sample.feature.dhash and len(sample.feature.dhash) == 64
  assert sample.feature.shape and len(sample.feature.shape) == 164
  cropped = picture(raw, region=Region(left=0, top=0, right=0.5, bottom=1))
  assert cropped.feature.shape != sample.feature.shape
  for wire in (
    {},
    {"query": " ", "features": ["words"]},
    {"reference": {"image_base64": "xx", "block": 1}, "features": ["shape"]},
    {"query": "a", "features": ["shape"]},
    {"reference": {"block": 1, "region": {"left": 1, "right": 0}}, "features": ["shape"]},
    {"reference": {"image_base64": "xx", "at_ms": 0}, "features": ["semantic"]},
    {"reference": {"block": 1}, "features": ["exact", "exact"]},
    {"reference": {"block": 1}, "features": ["words"]},
    {"reference": {"audio_base64": "a"}, "features": ["semantic"]},
    {"reference": {"block": 1}, "query": "sea", "features": ["lexical"]},
  ):
    with pytest.raises(ValidationError):
      FeatureQuery.model_validate(wire)


def test_real_sound_and_frame_positions():
  output = BytesIO()
  with wave.open(output, "wb") as f:
    f.setparams((1, 2, 16000, 0, "NONE", ""))
    f.writeframes((np.arange(96000, dtype=np.int16) % 3000).tobytes())
  audio = extract("audio", output.getvalue())
  assert [s.feature.at_ms for s in audio if s.feature.sound] == [0, 5000]
  assert all(len(s.feature.sound or ()) == 64 for s in audio[1:])
  video = extract("video", _make_video(colors=(16, 16, 224, 224), audio=True))
  assert [s.feature.at_ms for s in video if s.feature.kind == "frame"] == [0, 2000]
  assert not any(s.feature.state == "decode_failed" for s in video)


def test_x_available_is_readable_and_unavailability_keeps_reason():
  fields = {
    "type": "photo",
    "id": "123",
    "url": "https://pbs.twimg.com/media/Captured?format=png&name=orig",
  }
  yes = TwitterMedia.model_validate({**fields, "unavailable": "Available"})
  no = TwitterMedia.model_validate({**fields, "unavailable": "Protected"})
  assert yes.unavailable is None and _download_urls(yes) == (yes.url,)
  assert no.unavailable == "Protected" and not _download_urls(no)


def test_native_fusion_and_receipts(monkeypatch, async_runner):
  dialect = DashScopeMediaDialect()
  config = DashScopeMediaConfig(api_key="unused", monthly_budget_cny="3")
  jpeg = picture(drawing()).jpeg
  request = dialect.prepare_media_embedding(config, "qwen3-vl-embedding", "猫", jpeg, 256)
  assert request.tariff.currency == "CNY"
  assert request.tariff.input_cost(22, 64) == 130600
  assert request.tariff.provider_monthly_nano == 3_000_000_000

  async def respond(self, url, *, headers, json):
    assert json["parameters"] == {"dimension": 256, "enable_fusion": True}
    text, image = json["input"]["contents"]
    assert text == {"text": "猫"}
    assert base64.b64decode(image["image"].split(",")[1]) == jpeg
    return responses.pop(0)

  responses = [
    httpx.Response(
      200,
      json={
        "output": {"embeddings": [{"index": 0, "embedding": [1] * 256}]},
        "usage": {"input_tokens": 22, "image_tokens": 64, "total_tokens": 86},
      },
    ),
    httpx.Response(400, json={"code": "DataInspectionFailed", "message": "private"}),
    httpx.Response(200, json={"output": {"embeddings": []}}),
  ]
  monkeypatch.setattr(httpx.AsyncClient, "post", respond)
  assert async_runner.run(request.send()) == ((1.0,) * 256, 22, 64)
  with pytest.raises(AIContentRejected) as error:
    async_runner.run(request.send())
  assert "private" not in str(error.value)
  with pytest.raises(AIOutputContractError):
    async_runner.run(request.send())


def test_runtime_key_is_optional_only_with_provider_key(monkeypatch):
  monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
  with pytest.raises(ValidationError):
    DashScopeMediaConfig.model_validate({"monthly_budget_cny": "2"})
  monkeypatch.setenv("DASHSCOPE_API_KEY", "test-secret")
  config = DashScopeMediaConfig.model_validate({"monthly_budget_cny": "0"})
  assert config.api_key.get_secret_value() == "test-secret"
  assert "test-secret" not in str(config)
