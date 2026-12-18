"""Video Resolver projection, faithful text, and deployment configuration."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pydantic
import pytest

from app.routes.deployment_config import ROUTER as CONFIG_ROUTER
from inkcre_core.business import deployment_config
from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base import commands
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.resolver import video, video_faithful
from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupConfig,
  OpenSubtitlesLookupProvider,
)
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_SCHEMA,
  VideoFaithfulText,
  VideoResolver,
  VideoResolverConfig,
  VideoSolvedContent,
)
from inkcre_core.business.info_base.resolver.video_media import (
  AudioChunk,
  SubtitleCue,
  VideoKeyframe,
  extract_keyframes,
)
from inkcre_core.persistence.info_base import uow
from inkcre_core.schemas.ai import (
  AudioContentPart,
  ImageContentPart,
  OCRResult,
  TranscriptionResult,
  TranscriptionSegment,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.main import GraphBlockIDMapping, SubmitGraphResult
from inkcre_core.schemas.info_base.relation import RelationModel
from tests.info_base.resolver.test_video_media import _make_video


_LOOKUP = {"api_key": "fake-subtitle-key", "username": "user", "password": "fake-password"}
_SRT = "1\n00:00:04,000 --> 00:00:07,000\nLinked subtitle\n"
_CONFIG_KEY = VIDEO_RESOLVER_CONFIG_KEY
_CONFIG_SCHEMA = VIDEO_RESOLVER_CONFIG_SCHEMA


def test_deployment_config_persists_credentials_without_exposing_validation_input(
  monkeypatch, async_runner
):
  rows: dict[str, DeploymentConfigModel] = {}

  class Repository:
    async def replace(self, key, schema, value):
      # Apply a JSON round trip at the same boundary as the JSONB repository.
      now = datetime.now(timezone.utc)
      rows[key] = DeploymentConfigModel(
        key=key,
        schema_id=schema,
        value=json.loads(json.dumps(value)),
        created_at=now,
        updated_at=now,
      )
      return rows[key], True

    async def get(self, key, *, for_update=False):
      return rows.get(key)

    async def save(self, record):
      record.value = json.loads(json.dumps(record.value))

  @asynccontextmanager
  async def transaction() -> AsyncGenerator[Repository, None]:
    yield Repository()

  monkeypatch.setattr(deployment_config, "configuration_transaction", transaction)

  async def round_trip():
    view = await DeploymentConfigService.replace(
      _CONFIG_KEY,
      _CONFIG_SCHEMA,
      {
        "text_model": 3,
        "subtitle_lookup": _LOOKUP,
      },
    )
    await DeploymentConfigService.patch(_CONFIG_KEY, {"text_model": 4})
    restored = await DeploymentConfigService.get(_CONFIG_KEY)
    assert isinstance(restored, VideoResolverConfig)
    assert restored.text_model == 4 and restored.subtitle_lookup is not None
    assert restored.subtitle_lookup.api_key.get_secret_value() == _LOOKUP["api_key"]
    assert restored.subtitle_lookup.password is not None
    assert restored.subtitle_lookup.password.get_secret_value() == _LOOKUP["password"]
    mask = "**********"
    assert restored.model_dump(mode="json")["subtitle_lookup"]["password"] == mask
    assert restored.model_dump(mode="json")["subtitle_lookup"]["api_key"] == mask
    assert rows[_CONFIG_KEY].value["subtitle_lookup"]["api_key"] == _LOOKUP["api_key"]
    assert rows[_CONFIG_KEY].value["subtitle_lookup"]["password"] == _LOOKUP["password"]
    for secret in (_LOOKUP["api_key"], _LOOKUP["password"]):
      assert secret not in repr(restored)
      assert secret not in repr(view)
      assert secret not in repr(rows[_CONFIG_KEY])

  async_runner.run(round_trip())

  invalid = {"subtitle_lookup": {**_LOOKUP, "languages": None}, "text_model": 3}
  for bad_value in (invalid, {**invalid, "unexpected": _LOOKUP}):
    with pytest.raises(pydantic.ValidationError) as error:
      VideoResolverConfig.model_validate(bad_value)
    assert _LOOKUP["api_key"] not in str(error.value)
    assert _LOOKUP["password"] not in str(error.value)
  app = FastAPI()
  app.include_router(CONFIG_ROUTER)
  client = TestClient(app)
  for body in (
    {"value": invalid},
    {
      "schema": _CONFIG_SCHEMA,
      "value": {**invalid, "subtitle_lookup": [_LOOKUP]},
    },
  ):
    response = client.put(f"/configs/{_CONFIG_KEY}", json=body)
    assert response.status_code == 422
    assert _LOOKUP["api_key"] not in response.text
    assert _LOOKUP["password"] not in response.text


class _Scene:
  """In-memory graph boundary with real Resolver dispatch and materialization."""

  def __init__(self, monkeypatch):
    self.config = VideoResolverConfig(transcript_model=11, text_model=12)
    self.invalid_models: set[int] = set()
    self.solved = VideoSolvedContent(
      content=bytes(131_072),
      byte_size=131_072,
      detected_media_type="video/mp4",
      container="mp4",
      video_codec="mpeg4",
      duration_ms=125_000,
      width=30,
      height=20,
      frame_rate=1,
      subtitles=(),
      has_audio=True,
    )
    self.frames = tuple(
      VideoKeyframe(i * 1000, bytes([i]), "image/jpeg") for i in range(11)
    )
    self.blocks = {1: BlockModel(id=1, resolver="core.video.v1", content="Briefing.mp4")}
    self.relations: list[RelationModel] = []
    self.in_transaction = False
    self.writes: list[tuple[str, BlockModel]] = []
    self.frame_extractions = 0
    self.ocr_text_override: str | None = None
    self.asr_calls: list[int] = []
    self.ocr_calls: list[int] = []
    self.requirements: list[tuple[int, AIExecutionRequirement]] = []
    self.inspections = 0
    self.fail_asr: set[bytes] = set()
    self.fail_ocr: set[bytes] = set()

    register_core_resolvers()
    monkeypatch.setattr(video, "graph_uow", self.graph)
    monkeypatch.setattr(uow, "graph_uow", self.graph)
    monkeypatch.setattr(commands, "persist_graph", self.persist)
    monkeypatch.setattr(DeploymentConfigService, "get", self.get_config)
    monkeypatch.setattr(
      VideoResolver, "_get_solved_content", lambda _resolver, **kw: self.inspect(**kw)
    )
    monkeypatch.setattr(AIManager, "can_execute", self.ai_can_execute)
    monkeypatch.setattr(AIManager, "transcribe", self.transcribe)
    monkeypatch.setattr(AIManager, "ocr", self.ocr)
    monkeypatch.setattr(video_faithful, "extract_audio_chunks", self.extract_audio)
    monkeypatch.setattr(video_faithful, "extract_keyframes", self.extract_frames)

  @property
  def resolver(self):
    return VideoResolver(self.blocks[1])

  def seed_child(self, role: str, text: str, *, storage: int | None = None):
    child_id = max(self.blocks) + 1
    child = BlockModel(id=child_id, resolver="core.text.v1", content=text, storage=storage)
    self.blocks[child_id] = child
    self.link(1, child_id, role)
    return child

  def link(self, source: int, target: int, role: str):
    self.relations.append(
      RelationModel(id=len(self.relations) + 1, from_=source, to_=target, content=role)
    )

  @asynccontextmanager
  async def graph(self):
    assert not self.in_transaction
    self.in_transaction = True
    try:
      yield SimpleNamespace(
        blocks=SimpleNamespace(get=self.get_block, get_many=self.get_blocks),
        relations=SimpleNamespace(
          get_endpoint_page=self.get_page,
          get_outgoing_blocks=self.get_outgoing_blocks,
        ),
      )
    finally:
      self.in_transaction = False

  async def get_block(self, block_id, *, lock=False):
    return self.blocks.get(block_id)

  async def get_blocks(self, ids):
    return tuple(self.blocks[i] for i in dict.fromkeys(ids) if i in self.blocks)

  async def get_page(self, ids, *, endpoint, contents=(), limit):
    return tuple(
      edge
      for edge in reversed(self.relations)
      if (edge.from_ if endpoint == "from" else edge.to_) in ids
      and (not contents or edge.content in contents)
    )[:limit]

  async def get_outgoing_blocks(self, ids, content=None):
    return tuple(
      (edge, self.blocks[edge.to_])
      for edge in self.relations
      if edge.from_ in ids
      and (content is None or edge.content == content)
      and edge.to_ in self.blocks
    )

  async def persist(self, graph, _uow):
    assert self.in_transaction
    (block,) = graph.blocks
    (edge,) = graph.relations
    assert (edge.from_, edge.to_, block.resolver) == (1, block.id, "core.text.v1")
    child = self.seed_child(edge.content, block.content)
    self.writes.append((edge.content, child))
    return SubmitGraphResult(blocks=(GraphBlockIDMapping(local_id=block.id, id=child.id),))

  async def get_config(self, key):
    assert not self.in_transaction and key == VIDEO_RESOLVER_CONFIG_KEY
    return self.config

  async def inspect(self, *, refresh=False, materialize_missing=False):
    assert not self.in_transaction and not materialize_missing
    self.inspections += 1
    return self.solved

  async def ai_can_execute(self, model, requirement):
    assert not self.in_transaction
    self.requirements.append((model, requirement))
    return model not in self.invalid_models

  def extract_audio(self, data):
    assert not self.in_transaction and data == self.solved.content
    return (
      AudioChunk(0, 8000, b"a", "audio/wav"),
      AudioChunk(8000, 16000, b"b", "audio/wav"),
    )

  def extract_frames(self, data):
    assert not self.in_transaction and data == self.solved.content
    self.frame_extractions += 1
    return self.frames

  async def transcribe(self, model, part: AudioContentPart):
    assert not self.in_transaction
    self.asr_calls.append(model)
    if part.data in self.fail_asr:
      raise RuntimeError("provider failure containing fake-password")
    return TranscriptionResult(
      text="spoken",
      segments=(TranscriptionSegment(start_ms=1000, end_ms=1800, text="spoken"),),
    )

  async def ocr(self, model, part: ImageContentPart):
    assert not self.in_transaction
    self.ocr_calls.append(model)
    if part.data in self.fail_ocr:
      raise RuntimeError("failed frame")
    if self.ocr_text_override is not None:
      return OCRResult(text=self.ocr_text_override)
    return OCRResult(
      text={0: "Flight plan", 1: "Flight plan", 3: "Launch window"}.get(
        part.data[0], "No text."
      )
    )


@pytest.fixture
def scene(monkeypatch):
  return _Scene(monkeypatch)


@pytest.mark.parametrize(
  ("sibling", "filename", "content"),
  [
    (False, "Captions.srt", _SRT),
    (True, "Captions.vtt", "WEBVTT\n\n00:04.000 --> 00:07.000\nLinked subtitle"),
    (
      True,
      "Captions.ass",
      "[Events]\n"
      "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
      "Dialogue: 0,0:00:04.00,0:00:07.00,Default,,0,0,0,,Linked subtitle",
    ),
  ],
)
def test_linked_subtitles_before_embedded(scene, async_runner, sibling, filename, content):
  scene.blocks[2] = BlockModel(id=2, resolver="core.text.v1", content=filename)
  scene.blocks[3] = BlockModel(id=3, resolver="core.file.v1", content=content)
  scene.link(2, 1, "has attachment")
  scene.link(2 if sibling else 1, 3, "has attachment")
  scene.solved = replace(scene.solved, subtitle_cues=(SubtitleCue(0, 2000, "Embedded"),))
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert result.subtitle == "[00:04] Linked subtitle"
  assert not scene.asr_calls


def test_embedded_subtitle_skips_asr_and_ocr_is_independent(scene, async_runner):
  scene.solved = replace(scene.solved, subtitle_cues=(SubtitleCue(5000, 6000, "Embedded"),))
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert result == VideoFaithfulText(
    subtitle="[00:05] Embedded",
    text="[00:00] Flight plan\n[00:03] Launch window",
  )
  assert not scene.asr_calls
  assert scene.ocr_calls == [12] * len(scene.frames)


def test_audio_and_ocr_use_configured_canonical_capabilities(scene, async_runner):
  scene.config = VideoResolverConfig(transcript_model=21, text_model=22)
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert scene.asr_calls == [21, 21]
  assert scene.ocr_calls == [22] * len(scene.frames)
  assert set(scene.requirements) == {
    (
      21,
      AIExecutionRequirement("transcription", frozenset({"audio"}), frozenset({"text"})),
    ),
    (22, AIExecutionRequirement("ocr", frozenset({"image"}), frozenset({"text"}))),
  }
  assert result.transcript == "[00:01] spoken\n[00:09] spoken"
  assert result.text == "[00:00] Flight plan\n[00:03] Launch window"


def test_explicit_model_rejection_never_switches_models(scene, async_runner):
  scene.invalid_models = {11, 12}
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert {model for model, _ in scene.requirements} == {11, 12}
  assert result == VideoFaithfulText()
  assert not scene.asr_calls and not scene.ocr_calls and not scene.frame_extractions


def test_public_hash_match_skips_asr(scene, async_runner, monkeypatch):
  scene.config = scene.config.model_copy(
    update={
      "subtitle_lookup": OpenSubtitlesLookupConfig.model_validate(_LOOKUP),
    }
  )
  paths = []

  def handle(request):
    assert not scene.in_transaction
    paths.append(request.url.path)
    if request.url.path.endswith("/subtitles"):
      assert request.url.params["moviehash"] == "0000000000020000"
      return httpx.Response(
        200,
        json={
          "data": [
            {
              "attributes": {
                "moviehash_match": True,
                "files": [{"file_id": 9}],
              }
            }
          ]
        },
      )
    if request.url.path.endswith("/login"):
      assert json.loads(request.content)["password"] == _LOOKUP["password"]
      return httpx.Response(200, json={"token": "test"})
    if request.url.path.endswith("/download"):
      return httpx.Response(200, json={"link": "https://example.test/clip.srt"})
    return httpx.Response(200, text=_SRT)

  monkeypatch.setattr(
    video_faithful,
    "OpenSubtitlesLookupProvider",
    lambda cfg: OpenSubtitlesLookupProvider(cfg, transport=httpx.MockTransport(handle)),
  )
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert paths == ["/api/v1/subtitles", "/api/v1/login", "/api/v1/download", "/clip.srt"]
  assert result.subtitle == "[00:04] Linked subtitle"
  assert not scene.asr_calls


def test_channel_and_chunk_failures_preserve_remaining_text(
  scene, async_runner, monkeypatch
):
  scene.config = scene.config.model_copy(
    update={
      "subtitle_lookup": OpenSubtitlesLookupConfig.model_validate(_LOOKUP),
    }
  )
  scene.blocks[1].content = "storage pointer"
  scene.blocks[2] = BlockModel(
    id=2, resolver="core.text.v1", content='{"title":"Launch briefing"}'
  )
  scene.link(2, 1, "clip")
  scene.fail_asr = {b"a"}
  scene.fail_ocr = {b"\x00"}
  warnings = []

  class Lookup:
    def __init__(self, config):
      pass

    async def lookup(self, data, *, query, video_duration_ms):
      assert not scene.in_transaction
      assert query == "Launch briefing" and video_duration_ms == 125_000
      raise RuntimeError("fake-password")

  monkeypatch.setattr(video_faithful, "OpenSubtitlesLookupProvider", Lookup)
  monkeypatch.setattr(
    video_faithful.LOGGER, "warning", lambda msg, *, extra: warnings.append(extra)
  )
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert result.transcript == "[00:09] spoken"
  assert result.text == "[00:01] Flight plan\n[00:03] Launch window"
  assert {row["channel"] for row in warnings} == {
    "public_subtitle",
    "transcript_chunk",
    "ocr_frame",
  }
  assert "fake-password" not in str(warnings)


def test_faithful_text_is_projected_with_typed_options():
  contracts = {
    contract.name: contract
    for contract in ResolverManager.get_method_contracts("core.video.v1")
  }
  assert contracts["get_faithful_text"].input_model().model_dump() == {
    "refresh": False,
    "materialize_missing": True,
    "include_transcript_with_subtitle": False,
  }
  assert "get_faithful_text_channels" in contracts
  assert "prepare_for_interpretation" not in contracts
  assert json.loads(VideoFaithfulText(subtitle="caption").model_dump_json()) == {
    "subtitle": "caption",
    "transcript": None,
    "text": None,
  }


@pytest.mark.parametrize("refresh", [False, True])
def test_read_only_reads_latest_materialized_children(
  scene, async_runner, monkeypatch, refresh
):
  scene.seed_child("subtitle", "Old caption")
  scene.seed_child("subtitle", "Latest caption")
  scene.seed_child("transcript", "Stored transcript")
  scene.seed_child("text", "Stored OCR")
  scene.seed_child("interpretation", "Agent interpretation")

  def forbidden(*args, **kwargs):
    pytest.fail("read-only faithful text must use only materialized child rows")

  monkeypatch.setattr(BlockModel, "get_hydrated_content", forbidden)
  monkeypatch.setattr(DeploymentConfigService, "get", forbidden)
  monkeypatch.setattr(video_faithful, "OpenSubtitlesLookupProvider", forbidden)

  result = async_runner.run(
    scene.resolver.get_faithful_text(
      refresh=refresh, materialize_missing=False, include_transcript_with_subtitle=True
    )
  )
  assert result == VideoFaithfulText(
    subtitle="Latest caption", transcript="Stored transcript", text="Stored OCR"
  )
  assert not scene.inspections and not scene.frame_extractions and not scene.requirements
  assert not scene.writes


@pytest.mark.parametrize(
  ("refresh", "include_transcript", "expected_calls"),
  [
    (False, False, 0),
    (False, True, 2),
    (True, False, 2),
  ],
)
def test_subtitled_video_asr_policy(
  scene, async_runner, refresh, include_transcript, expected_calls
):
  scene.config = VideoResolverConfig(transcript_model=11)
  scene.solved = replace(scene.solved, subtitle_cues=(SubtitleCue(0, 2000, "Embedded"),))
  scene.seed_child("subtitle", "[00:00] Embedded")
  result = async_runner.run(
    scene.resolver.get_faithful_text(
      refresh=refresh, include_transcript_with_subtitle=include_transcript
    )
  )
  assert result.subtitle == "[00:00] Embedded"
  assert len(scene.asr_calls) == expected_calls
  assert (result.transcript is not None) == bool(expected_calls)
  assert [role for role, _ in scene.writes] == (["transcript"] if expected_calls else [])


@pytest.mark.parametrize("removed", [False, True])
def test_provider_result_cannot_attach_to_stale_video(
  scene, async_runner, monkeypatch, removed
):
  version = datetime(2026, 1, 1, tzinfo=timezone.utc)
  scene.blocks[1].updated_at = version
  resolver = scene.resolver
  transcribe = scene.transcribe

  async def change_video_during_transcription(*args, **kwargs):
    if removed:
      scene.blocks.pop(1, None)
    else:
      old = scene.blocks[1]
      scene.blocks[1] = old.model_copy(
        update={"updated_at": version + timedelta(seconds=1)}
      )
    return await transcribe(*args, **kwargs)

  monkeypatch.setattr(AIManager, "transcribe", change_video_during_transcription)
  async_runner.run(resolver.get_faithful_text(refresh=True))
  assert scene.asr_calls and not scene.writes


def test_refresh_appends_changed_text_and_preserves_empty_or_unchanged_roles(
  scene, async_runner
):
  scene.solved = replace(
    scene.solved, subtitle_cues=(SubtitleCue(0, 1000, "Changed caption"),)
  )
  original = scene.seed_child("subtitle", "Original caption")
  old_transcript = scene.seed_child("transcript", "[00:01] spoken\n[00:09] spoken")
  old_ocr = scene.seed_child("text", "Original OCR")
  scene.ocr_text_override = "No text."
  resolver = scene.resolver

  result = async_runner.run(resolver.get_faithful_text(refresh=True))
  assert result == VideoFaithfulText(
    subtitle="[00:00] Changed caption",
    transcript=old_transcript.content,
    text=old_ocr.content,
  )
  [(role, new)] = scene.writes
  assert role == "subtitle" and new.id != original.id
  assert scene.blocks[original.id].content == "Original caption"
  assert async_runner.run(resolver.get_faithful_text(materialize_missing=False)) == result
  assert async_runner.run(resolver.get_faithful_text(refresh=True)) == result
  assert len(scene.writes) == 1


def test_ocr_and_visual_sampling_share_deduplicated_keyframes(
  scene, async_runner, monkeypatch
):
  content = _make_video(colors=(12, 12, 210, 212, 12, 12))
  scene.solved = video._inspect_video(content)
  scene.config = VideoResolverConfig(text_model=12)

  def extract(data):
    assert data == content and not scene.in_transaction
    scene.frame_extractions += 1
    return extract_keyframes(data)

  async def ocr(model, part):
    scene.ocr_calls.append(model)
    assert part.mime_type == "image/jpeg"
    return OCRResult(text=f"Caption {len(scene.ocr_calls)}")

  monkeypatch.setattr(video_faithful, "extract_keyframes", extract)
  monkeypatch.setattr(AIManager, "ocr", ocr)
  result = async_runner.run(
    scene.resolver.prepare_for_interpretation(include_keyframes=True)
  )
  assert result.solved == scene.solved and result.title_hint == "Briefing.mp4"
  assert [frame.timestamp_ms for frame in result.keyframes] == [0, 2000, 4000]
  assert scene.inspections == scene.frame_extractions == 1
  assert scene.ocr_calls == [12, 12, 12]
  assert (
    result.faithful_text.text == "[00:00] Caption 1\n[00:02] Caption 2\n[00:04] Caption 3"
  )


def test_lexical_uses_faithful_pipeline_without_inline_child_text(scene, async_runner):
  scene.solved = replace(
    scene.solved, subtitle_cues=(SubtitleCue(0, 1000, "Embedded"),), subtitles=("Embedded",)
  )
  scene.blocks[2] = BlockModel(id=2, resolver="core.file.v1", content=_SRT)
  scene.link(1, 2, "attachment")
  resolver = scene.resolver
  lexical = async_runner.run(resolver.get_text(context="lexical", refresh=True))
  assert "video" in lexical and "width: 30" in lexical
  assert "Linked subtitle" not in lexical and "Flight plan" not in lexical
  result = async_runner.run(resolver.get_faithful_text(materialize_missing=False))
  assert result.subtitle == "[00:04] Linked subtitle"
  assert result.text == "[00:00] Flight plan\n[00:03] Launch window"
  assert result.transcript == "[00:01] spoken\n[00:09] spoken"
  assert scene.inspections == scene.frame_extractions == 1
  assert async_runner.run(resolver.get_text(context="lexical")) == lexical
  assert len(scene.writes) == 3


def test_read_only_hydrates_storage_backed_text_child_without_reading_video(
  scene, async_runner, monkeypatch
):
  stored = scene.seed_child("subtitle", "blob-pointer", storage=-4)
  hydrated = []

  async def hydrate(block, *, refresh=False):
    del refresh
    assert block.id == stored.id
    hydrated.append(block.id)
    return "Stored subtitle from blob"

  monkeypatch.setattr(BlockModel, "get_hydrated_content", hydrate)
  result = async_runner.run(scene.resolver.get_faithful_text(materialize_missing=False))
  assert result == VideoFaithfulText(subtitle="Stored subtitle from blob")
  assert hydrated == [stored.id]
  assert not scene.inspections and not scene.writes


def test_direct_subtitle_file_edge_is_parsed_and_materialized(scene, async_runner):
  scene.blocks[2] = BlockModel(id=2, resolver="core.file.v1", content=_SRT)
  scene.link(1, 2, "subtitle")
  result = async_runner.run(scene.resolver.get_faithful_text())
  assert result.subtitle == "[00:04] Linked subtitle"
  assert any(
    role == "subtitle" and block.resolver == "core.text.v1" for role, block in scene.writes
  )


def test_projected_channels_use_persisted_identity(scene, async_runner):
  source = "  hello world\n[00:00:01.000] second line\n"
  child = scene.seed_child("subtitle", source)
  scene.config = VideoResolverConfig(text_model=12)
  scene.ocr_text_override = "OCR"

  async def verify():
    index = await scene.resolver.get_faithful_text_channels()
    subtitle, ocr = index.channels
    assert subtitle.model_dump() == {
      "role": "subtitle",
      "block_id": child.id,
      "total_chars": len(source),
    }
    assert ocr.model_dump() == {
      "role": "text",
      "block_id": scene.writes[0][1].id,
      "total_chars": len("[00:00] OCR"),
    }
    assert index == await scene.resolver.get_faithful_text_channels(
      materialize_missing=False
    )

  async_runner.run(verify())
