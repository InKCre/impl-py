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
  VideoChannelCoverage,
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
from inkcre_core.schemas.info_base.block import BlockModel, FileMetadata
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
  monkeypatch.setattr(deployment_config, "configuration_read", transaction)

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
      RelationModel(
        id=len(self.relations) + 1, from_block_id=source, to_block_id=target, content=role
      )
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

  async def get_page(self, ids, *, endpoint, contents=(), limit, cursor=None):
    return tuple(
      edge
      for edge in reversed(self.relations)
      if (edge.from_block_id if endpoint == "from" else edge.to_block_id) in ids
      and (not contents or edge.content in contents)
      and (cursor is None or edge.id < cursor)
    )[:limit]

  async def get_outgoing_blocks(self, ids, content, *, include_prefixed=False):
    return tuple(
      (edge, self.blocks[edge.to_block_id])
      for edge in self.relations
      if edge.from_block_id in ids
      and (
        edge.content == content
        or (include_prefixed and edge.content.startswith(f"{content}:"))
      )
      and edge.to_block_id in self.blocks
    )

  async def persist(self, graph, _uow):
    assert self.in_transaction
    (block,) = graph.blocks
    (edge,) = graph.relations
    assert (edge.from_block_id, edge.to_block_id, block.resolver) == (
      1,
      block.id,
      "core.text.v1",
    )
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
  "content",
  [
    _SRT,
    "WEBVTT\n\n00:04.000 --> 00:07.000\nLinked subtitle",
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:04.00,0:00:07.00,Default,,0,0,0,,Linked subtitle",
  ],
)
def test_linked_subtitles_before_embedded(scene, async_runner, content):
  scene.blocks[3] = BlockModel(id=3, resolver="core.file.v1", content=content)
  scene.link(1, 3, "subtitle")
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


def test_public_hash_match_preserves_provenance_and_does_not_suppress_asr(
  scene, async_runner, monkeypatch
):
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
                "language": "en",
                "release": "Public edition",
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
  scene.solved = replace(scene.solved, duration_ms=10_000)
  scene.fail_asr = {b"a", b"b"}

  async def verify():
    index = await scene.resolver.get_faithful_text_channels()
    assert scene.asr_calls == [11, 11]
    subtitle, _ = index.channels
    assert subtitle.source == "external_lookup" and subtitle.complete
    assert subtitle.provenance == {
      "provider": "opensubtitles",
      "match_method": "moviehash",
      "external_file_id": 9,
      "language": "en",
      "release": "Public edition",
      "moviehash": "0000000000020000",
      "subtitle_end_ms": 7000,
      "video_duration_ms": 10_000,
    }
    scene.fail_asr.clear()
    result = await scene.resolver.get_faithful_text()
    assert result.subtitle == "[00:04] Linked subtitle" and result.transcript
    assert scene.asr_calls == [11] * 4
    explicit = scene.seed_child("subtitle", "Confirmed caption")
    scene.link(1, subtitle.block_id, scene.writes[0][0])
    index = await scene.resolver.get_faithful_text_channels(materialize_missing=False)
    assert index.channels[0].block_id == explicit.id
    assert index.channels[0].source == "confirmed"

  async_runner.run(verify())
  assert paths == ["/api/v1/subtitles", "/api/v1/login", "/api/v1/download", "/clip.srt"]
  assert scene.writes[0][0].startswith("subtitle:external:v1:")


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
  scene.link(1, 2, "Title")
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
  scene.link(1, 2, "subtitle")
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
  content, child = scene.writes[0]
  assert content == 'subtitle:linked:v1:{"source_block_id":2}'
  view = async_runner.run(scene.resolver.get_faithful_text_channels())
  assert view.channels[0].source == "linked_subtitle"
  assert view.channels[0].block_id == child.id
  assert view.channels[0].provenance == {"source_block_id": 2}
  assert sum(role.startswith("subtitle:") for role, _ in scene.writes) == 1
  assert not scene.asr_calls

  new_id = max(scene.blocks) + 1
  scene.blocks[new_id] = BlockModel(
    id=new_id,
    resolver="core.file.v1",
    content=_SRT.replace("Linked subtitle", "New source"),
  )
  scene.link(1, new_id, "subtitle")
  new = async_runner.run(scene.resolver.get_faithful_text_channels()).channels[0]
  assert new.block_id != child.id and new.provenance == {"source_block_id": new_id}
  assert sum(role.startswith("subtitle:") for role, _ in scene.writes) == 2


def test_projected_channels_use_persisted_identity(scene, async_runner):
  source = "  hello world\n[00:00:01.000] second line\n"
  child = scene.seed_child("subtitle", source)
  scene.config = VideoResolverConfig(text_model=12)
  scene.ocr_text_override = "OCR"

  async def verify():
    index = await scene.resolver.get_faithful_text_channels()
    subtitle, ocr = index.channels
    assert subtitle.model_dump(exclude_none=True) == {
      "role": "subtitle",
      "block_id": child.id,
      "total_chars": len(source),
      "source": "confirmed",
      "complete": True,
    }
    assert ocr.model_dump(exclude_none=True) == {
      "role": "text",
      "block_id": scene.writes[0][1].id,
      "total_chars": len("[00:00] OCR"),
      "source": "ocr",
      "complete": True,
    }
    assert index == await scene.resolver.get_faithful_text_channels(
      materialize_missing=False
    )

  async_runner.run(verify())


@pytest.mark.parametrize("direct", [True, False])
def test_non_subtitle_edges_do_not_supply_subtitles_or_parent_title(
  scene, async_runner, direct
):
  scene.blocks[1].content = "storage pointer"
  scene.blocks[2] = BlockModel(
    id=2, resolver="core.text.v1", content='{"title":"Wrong title"}'
  )
  scene.blocks[3] = BlockModel(id=3, resolver="core.file.v1", content=_SRT)
  scene.link(2, 1, "attachment")
  scene.link(1 if direct else 2, 3, "Captions.srt")

  prepared = async_runner.run(scene.resolver.prepare_for_interpretation())
  assert prepared.title_hint is None and prepared.faithful_text.subtitle is None
  assert prepared.faithful_text.transcript


def test_file_metadata_filename_precedes_explicit_title(scene, async_runner):
  scene.blocks[1].storage = 10
  scene.blocks[1].content = FileMetadata(filename="Owned name.mp4").wrap("storage pointer")
  title = scene.seed_child("FILE NAME", "Other title")
  prepared = async_runner.run(scene.resolver.prepare_for_interpretation())
  assert prepared.title_hint == "Owned name.mp4"
  scene.blocks[1].content = "storage pointer"
  for _ in range(21):
    scene.link(1, title.id, "attachment")
  prepared = async_runner.run(scene.resolver.prepare_for_interpretation())
  assert prepared.title_hint == "Other title"


def test_partial_channels_retry_and_keep_complete_precedence(scene, async_runner):
  scene.fail_asr = {b"a"}
  scene.fail_ocr = {b"\x00"}

  async def verify():
    initial = await scene.resolver.get_faithful_text_channels()
    transcript, ocr = initial.channels
    assert (transcript.source, ocr.source) == ("asr", "ocr")
    assert not transcript.complete and not ocr.complete
    assert transcript.coverage == VideoChannelCoverage(
      completed_units=1, failed_units=1, total_units=2
    )
    assert ocr.coverage == VideoChannelCoverage(
      completed_units=10, failed_units=1, total_units=11
    )
    assert [role for role, _ in scene.writes] == [
      'transcript:partial:v1:{"completed_units":1,"failed_units":1,"total_units":2}',
      'text:partial:v1:{"completed_units":10,"failed_units":1,"total_units":11}',
    ]
    assert (
      await scene.resolver.get_faithful_text_channels(materialize_missing=False) == initial
    )
    assert len(scene.asr_calls) == 2 and len(scene.ocr_calls) == 11
    assert await scene.resolver.get_faithful_text_channels() == initial
    assert len(scene.asr_calls) == 4 and len(scene.ocr_calls) == 22
    assert len(scene.writes) == 2

    scene.fail_asr.add(b"b")
    scene.ocr_text_override = "NO VISIBLE TEXT"
    assert await scene.resolver.get_faithful_text_channels() == initial
    assert len(scene.writes) == 2

    scene.ocr_text_override = None
    scene.fail_ocr.add(b"\x02")  # This changes coverage while leaving OCR text intact.
    changed = (await scene.resolver.get_faithful_text_channels()).channels[1]
    assert changed.block_id != ocr.block_id and changed.total_chars == ocr.total_chars
    assert changed.coverage == VideoChannelCoverage(
      completed_units=9, failed_units=2, total_units=11
    )
    scene.fail_ocr.remove(b"\x02")
    repeated = (await scene.resolver.get_faithful_text_channels()).channels[1]
    assert repeated.block_id != changed.block_id and repeated.coverage == ocr.coverage

    scene.fail_asr.clear()
    scene.fail_ocr.clear()
    complete = await scene.resolver.get_faithful_text_channels()
    assert all(
      channel.complete and channel.coverage is None for channel in complete.channels
    )
    assert [role for role, _ in scene.writes[-2:]] == ["transcript", "text"]
    for role, _ in scene.writes[:2]:
      scene.seed_child(role, "Newer partial")
    assert (
      await scene.resolver.get_faithful_text_channels(materialize_missing=False) == complete
    )

  async_runner.run(verify())


def test_linked_subtitle_invalidation_on_update_and_unlink(scene, async_runner):
  scene.config = VideoResolverConfig()
  t1 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
  t2 = t1 + timedelta(minutes=5)
  srt_block = BlockModel(id=20, resolver="core.file.v1", content=_SRT, updated_at=t1)
  scene.blocks[20] = srt_block
  scene.link(1, 20, "subtitle")

  async def verify():
    first = await scene.resolver.get_faithful_text_channels()
    assert len(first.channels) == 1
    assert first.channels[0].source == "linked_subtitle"
    assert first.channels[0].provenance == {
      "source_block_id": 20,
      "source_updated_at": t1.isoformat(),
    }

    # Updating the linked subtitle file invalidates the old normalization.
    scene.blocks[20] = BlockModel(
      id=20,
      resolver="core.file.v1",
      content="1\n00:00:01,000 --> 00:00:02,000\nUpdated caption\n",
      updated_at=t2,
    )
    updated = await scene.resolver.get_faithful_text()
    assert updated.subtitle == "[00:01] Updated caption"

    # Removing the explicit subtitle link invalidates normalized linked children.
    scene.relations = [
      edge
      for edge in scene.relations
      if not (edge.to_block_id == 20 and edge.content == "subtitle")
    ]
    unlinked = await scene.resolver.get_faithful_text(materialize_missing=False)
    assert unlinked.subtitle is None

  async_runner.run(verify())


def test_malformed_relation_and_blank_child_never_shadow_valid_channel(scene, async_runner):
  scene.config = VideoResolverConfig()
  scene.seed_child(
    'subtitle:external:v1:{"external_file_id":7,"match_method":"moviehash","provider":"opensubtitles"}',
    "[00:01] External cue",
  )
  scene.seed_child("subtitle", "   ")
  scene.seed_child("subtitle:external:v1:not-json", "[00:02] Corrupted")

  async def verify():
    channels = await scene.resolver.get_faithful_text_channels(materialize_missing=False)
    assert len(channels.channels) == 1
    assert channels.channels[0].source == "external_lookup"
    assert (await scene.resolver.get_faithful_text(materialize_missing=False)).subtitle == (
      "[00:01] External cue"
    )

  async_runner.run(verify())


def test_generic_file_label_is_not_used_as_title_hint(scene, async_runner):
  scene.blocks[1] = BlockModel(id=1, resolver="core.video.v1", content="opaque", storage=1)
  scene.blocks[30] = BlockModel(id=30, resolver="core.file.v1", content="opaque", storage=1)
  scene.blocks[31] = BlockModel(id=31, resolver="core.text.v1", content="Sintel")
  scene.link(1, 31, "title")
  scene.link(1, 30, "title")

  async def verify():
    assert await scene.resolver._title_hint() == "Sintel"

  async_runner.run(verify())


@pytest.mark.parametrize(
  ("text_model", "ocr_outputs", "expected_status"),
  [
    (None, (), "unconfigured"),
    (20, ("", ""), "no_visible_text"),
    (20, ("Detected title", ""), "extracted"),
    (20, ("Detected title", RuntimeError("boom")), "partial"),
    (20, (RuntimeError("boom"), RuntimeError("boom")), "failed"),
  ],
)
def test_prepare_for_interpretation_reports_sampling_and_ocr_status(  # noqa: PLR0913
  scene, async_runner, monkeypatch, text_model, ocr_outputs, expected_status
):
  scene.config = VideoResolverConfig(text_model=text_model)
  scene.frames = tuple(
    VideoKeyframe(timestamp_ms=index * 2000, data=b"jpeg", mime_type="image/jpeg")
    for index in range(8)
  )
  outputs = iter(ocr_outputs)

  async def fake_ocr(_cls, _model, _image):
    value = next(outputs, "")
    if isinstance(value, Exception):
      raise value
    return OCRResult(text=value)

  monkeypatch.setattr(AIManager, "ocr", classmethod(fake_ocr))

  async def verify():
    prepared = await scene.resolver.prepare_for_interpretation(include_keyframes=True)
    assert prepared.sampled_keyframe_count == 8
    assert len(prepared.keyframes) == 6
    assert prepared.ocr_status == expected_status
    if expected_status == "extracted":
      reused = await scene.resolver.prepare_for_interpretation(include_keyframes=True)
      assert reused.sampled_keyframe_count == 8
      assert reused.ocr_status == "reused"

  async_runner.run(verify())


def test_prepare_reports_failed_ocr_status_when_inspection_or_keyframes_fail(
  scene, async_runner, monkeypatch
):
  scene.config = VideoResolverConfig(text_model=20)
  scene.seed_child("subtitle", "[00:01] Fallback subtitle")

  async def fail_keyframes(_block_id, _solved):
    return None

  monkeypatch.setattr(video_faithful, "keyframes", fail_keyframes)
  prepared_kf_fail = async_runner.run(
    scene.resolver.prepare_for_interpretation(include_keyframes=True)
  )
  assert prepared_kf_fail.sampled_keyframe_count == 0
  assert prepared_kf_fail.ocr_status == "failed"

  async def fail_solve(*_args, **_kwargs):
    raise RuntimeError("storage unavailable")

  monkeypatch.setattr(scene.resolver, "get_solved_content", fail_solve)
  prepared_solve_fail = async_runner.run(
    scene.resolver.prepare_for_interpretation(include_keyframes=True)
  )
  assert prepared_solve_fail.sampled_keyframe_count == 0
  assert prepared_solve_fail.ocr_status == "failed"
