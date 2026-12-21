"""Unit tests for ImageResolver and AudioResolver canonical OCR/ASR materialization."""

import asyncio
from io import BytesIO
from types import SimpleNamespace
import wave

from PIL import Image
import pytest

from inkcre_core.business.ai import AIManager
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import materialization
from inkcre_core.business.info_base.resolver.audio import (
  AUDIO_RESOLVER_CONFIG_KEY,
  AudioResolver,
  AudioResolverConfig,
)
from inkcre_core.business.info_base.resolver.image import (
  IMAGE_RESOLVER_CONFIG_KEY,
  ImageResolver,
  ImageResolverConfig,
)
from inkcre_core.schemas.ai import OCRResult, TranscriptionResult, TranscriptionSegment
from inkcre_core.schemas.info_base.block import BlockModel


def _png_bytes() -> bytes:
  output = BytesIO()
  Image.new("RGB", (16, 16), color=(255, 255, 255)).save(output, format="PNG")
  return output.getvalue()


def _wav_bytes() -> bytes:
  output = BytesIO()
  with wave.open(output, "wb") as wav:
    wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
    wav.writeframes(b"\x00\x00" * 1600)
  return output.getvalue()


def test_image_resolver_uses_canonical_ocr_filters_sentinels_and_honors_refresh(
  monkeypatch: pytest.MonkeyPatch,
):
  png = _png_bytes()
  block = BlockModel(id=41, resolver="core.image.v1", content="pointer", storage=-4)
  resolver = ImageResolver(block)
  existing: list[BlockModel | None] = [None]
  saved: list[tuple[str, str, bool]] = []
  ocr_calls: list[tuple[int, str]] = []

  async def get_config(key: str):
    assert key == IMAGE_RESOLVER_CONFIG_KEY
    return ImageResolverConfig(text_model=7)

  async def get_raw(*, refresh: bool = False):
    del refresh
    return png

  async def get_transfer_url():
    return None

  async def missing_targets(block_id: int, contents: set[str]):
    assert block_id == 41 and contents == {"text"}
    return contents if existing[0] is None else set()

  async def save_child(parent, role, text, *, refresh: bool = False, **_kwargs):
    assert parent.id == 41
    saved.append((role, text, refresh))
    existing[0] = BlockModel(id=99, resolver="core.text.v1", content=text)
    return existing[0]

  responses = iter(
    [OCRResult(text="NO_VISIBLE_TEXT"), OCRResult(text="  Line A\nLine B  ")]
  )

  async def fake_ocr(_cls, model: int, image):
    ocr_calls.append((model, image.mime_type))
    return next(responses)

  monkeypatch.setattr(DeploymentConfigService, "get", get_config)
  monkeypatch.setattr(resolver, "get_raw_content", get_raw)
  monkeypatch.setattr(resolver, "get_transfer_url", get_transfer_url)
  monkeypatch.setattr(
    "inkcre_core.business.info_base.services.RelationService.missing_targets",
    missing_targets,
  )
  monkeypatch.setattr(materialization, "materialize_text_child", save_child)
  monkeypatch.setattr(AIManager, "ocr", classmethod(fake_ocr))

  # Sentinel response is filtered and does not materialize an empty child.
  asyncio.run(resolver.get_text(context="lexical", materialize_missing=True))
  assert ocr_calls == [(7, "image/png")]
  assert saved == []

  # Real OCR text materializes.
  asyncio.run(resolver.get_text(context="lexical", materialize_missing=True))
  assert saved == [("text", "Line A\nLine B", False)]

  # Ordinary call with existing child skips OCR.
  asyncio.run(resolver.get_text(context="lexical", materialize_missing=True))
  assert len(ocr_calls) == 2

  # refresh=True re-runs OCR and passes refresh=True to materialization.
  responses = iter([OCRResult(text="Updated OCR")])
  asyncio.run(resolver.get_text(context="lexical", refresh=True, materialize_missing=True))
  assert len(ocr_calls) == 3
  assert saved[-1] == ("text", "Updated OCR", True)


def test_audio_resolver_uses_canonical_transcription_and_honors_refresh(
  monkeypatch: pytest.MonkeyPatch,
):
  wav = _wav_bytes()
  block = BlockModel(id=42, resolver="core.audio.v1", content="pointer", storage=-4)
  resolver = AudioResolver(block)
  existing: list[SimpleNamespace | None] = [None]
  saved: list[tuple[str, str, bool]] = []
  asr_calls: list[tuple[int, str]] = []

  async def get_config(key: str):
    assert key == AUDIO_RESOLVER_CONFIG_KEY
    return AudioResolverConfig(transcript_model=9)

  async def get_raw(*, refresh: bool = False):
    del refresh
    return wav

  async def get_transfer_url():
    return None

  async def missing_targets(block_id: int, contents: set[str]):
    assert block_id == 42 and contents == {"transcript"}
    return contents if existing[0] is None else set()

  async def save_child(parent, role, text, *, refresh: bool = False, **_kwargs):
    assert parent.id == 42
    saved.append((role, text, refresh))
    existing[0] = SimpleNamespace(id=100)
    return existing[0]

  responses = iter(
    [
      TranscriptionResult(
        text="",
        segments=(TranscriptionSegment(start_ms=0, end_ms=1000, text="spoken line"),),
      ),
      TranscriptionResult(text="refreshed transcript"),
    ]
  )

  async def fake_transcribe(_cls, model: int, audio):
    asr_calls.append((model, audio.mime_type))
    return next(responses)

  monkeypatch.setattr(DeploymentConfigService, "get", get_config)
  monkeypatch.setattr(resolver, "get_raw_content", get_raw)
  monkeypatch.setattr(resolver, "get_transfer_url", get_transfer_url)
  monkeypatch.setattr(
    "inkcre_core.business.info_base.services.RelationService.missing_targets",
    missing_targets,
  )
  monkeypatch.setattr(materialization, "materialize_text_child", save_child)
  monkeypatch.setattr(AIManager, "transcribe", classmethod(fake_transcribe))

  asyncio.run(resolver.get_text(context="lexical", materialize_missing=True))
  assert asr_calls == [(9, "audio/wav")]
  assert saved == [("transcript", "spoken line", False)]

  # Ordinary call skips when child already exists.
  asyncio.run(resolver.get_text(context="lexical", materialize_missing=True))
  assert len(asr_calls) == 1

  # refresh=True re-runs transcription.
  asyncio.run(resolver.get_text(context="lexical", refresh=True, materialize_missing=True))
  assert len(asr_calls) == 2
  assert saved[-1] == ("transcript", "refreshed transcript", True)
