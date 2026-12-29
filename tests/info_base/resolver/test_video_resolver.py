"""Video Resolver projection, faithful text, and deployment configuration."""

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.engine import ASYNC_DB_ENGINE
from inkcre_core.business.ai import AIManager, requirements
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import video, video_faithful
from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupConfig,
  SubtitleLookupMatch,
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
from inkcre_core.business.info_base.services import BlockService, RelationService
from inkcre_core.schemas.ai import (
  AudioContentPart,
  ImageContentPart,
  OCRResult,
  TranscriptionResult,
  TranscriptionSegment,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from tests.database import (
  TestSession,
  read_block,
  read_relations,
  seed_block_ids,
  seed_blocks,
  seed_relation,
)
from tests.info_base.resolver.test_video_media import _make_video
from tests.media import media_graph as media_graph

_LOOKUP = {"api_key": "fake-subtitle-key", "username": "user", "password": "fake-password"}
_SRT = "1\n00:00:04,000 --> 00:00:07,000\nLinked subtitle\n"
pytestmark = [pytest.mark.database, pytest.mark.usefixtures("media_graph")]


async def test_deployment_config_round_trips_credentials_without_exposing_them():
  view = await DeploymentConfigService.replace(
    VIDEO_RESOLVER_CONFIG_KEY, VIDEO_RESOLVER_CONFIG_SCHEMA, {"subtitle_lookup": _LOOKUP}
  )
  await DeploymentConfigService.patch(VIDEO_RESOLVER_CONFIG_KEY, {"text_model": 4})
  restored = await DeploymentConfigService.get(VIDEO_RESOLVER_CONFIG_KEY)
  assert isinstance(restored, VideoResolverConfig) and restored.text_model == 4
  assert restored.subtitle_lookup == OpenSubtitlesLookupConfig.model_validate(_LOOKUP)
  with TestSession() as db:
    stored = db.get(DeploymentConfigModel, VIDEO_RESOLVER_CONFIG_KEY)
    assert stored is not None
  for key in ("api_key", "password"):
    assert stored.value["subtitle_lookup"][key] == _LOOKUP[key]
    assert restored.model_dump(mode="json")["subtitle_lookup"][key] == "**********"
    assert _LOOKUP[key] not in repr((restored, view, stored))


class _Scene:
  """Only codecs, model responses and deployment choices are simulated."""

  def __init__(self, monkeypatch):
    self.config = VideoResolverConfig(transcript_model=11, text_model=12)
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
    (self.root,) = seed_blocks(
      [BlockForm(resolver="core.video.v1", content="Briefing.mp4")]
    )
    self.seeded: set[int] = set()
    self.frame_extractions = 0
    self.ocr_text_override: str | None = None
    self.asr_calls: list[int] = []
    self.ocr_calls: list[int] = []
    self.available = AsyncMock(return_value=True)
    self.inspections = 0
    self.fail_asr: set[bytes] = set()
    self.fail_ocr: set[bytes] = set()

    monkeypatch.setattr(DeploymentConfigService, "get", self.get_config)
    monkeypatch.setattr(
      VideoResolver, "_get_solved_content", lambda _resolver, **kw: self.inspect(**kw)
    )
    monkeypatch.setattr(AIManager, "can_execute", self.available)
    monkeypatch.setattr(AIManager, "transcribe", self.transcribe)
    monkeypatch.setattr(AIManager, "ocr", self.ocr)
    monkeypatch.setattr(video_faithful, "extract_audio_chunks", self.extract_audio)
    monkeypatch.setattr(video_faithful, "extract_keyframes", self.extract_frames)

  @property
  def resolver(self):
    return VideoResolver(self.root)

  @staticmethod
  def in_transaction():
    pool = ASYNC_DB_ENGINE.pool
    assert isinstance(pool, AsyncAdaptedQueuePool)
    return pool.checkedout() > 0

  def seed_child(self, role: str, text: str, *, resolver="core.text.v1", storage=None):
    with TestSession.begin() as db:
      (child,) = seed_blocks(
        [BlockForm(resolver=resolver, content=text, storage=storage)], db
      )
      assert self.root.id is not None and child.id is not None
      edge = seed_relation(self.root.id, child.id, role, db)
    assert edge.id is not None
    self.seeded.add(edge.id)
    return child

  @property
  def writes(self):
    with TestSession() as db:
      assert self.root.id is not None
      edges = read_relations(self.root.id, include_in=False, db_session=db)
      return [
        (e.content, db.get(BlockModel, e.to_block_id))
        for e in sorted(edges, key=lambda e: e.id or 0)
        if e.id not in self.seeded
      ]

  async def get_config(self, key):
    assert not self.in_transaction() and key == VIDEO_RESOLVER_CONFIG_KEY
    return self.config

  async def inspect(self, *, refresh=False, materialize_missing=False):
    assert not self.in_transaction() and not materialize_missing
    self.inspections += 1
    return self.solved

  def extract_audio(self, data):
    assert not self.in_transaction() and data == self.solved.content
    return (
      AudioChunk(0, 8000, b"a", "audio/wav"),
      AudioChunk(8000, 16000, b"b", "audio/wav"),
    )

  def extract_frames(self, data):
    assert not self.in_transaction() and data == self.solved.content
    self.frame_extractions += 1
    return self.frames

  async def transcribe(self, model, part: AudioContentPart):
    assert not self.in_transaction()
    self.asr_calls.append(model)
    if part.data in self.fail_asr:
      raise RuntimeError("provider failure containing fake-password")
    return TranscriptionResult(
      text="spoken",
      segments=(TranscriptionSegment(start_ms=1000, end_ms=1800, text="spoken"),),
    )

  async def ocr(self, model, part: ImageContentPart):
    assert not self.in_transaction()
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


@pytest.mark.parametrize("available", [True, False])
async def test_only_configured_models_produce_timestamped_text(scene, available):
  scene.available.return_value = available
  result = await scene.resolver.get_faithful_text()
  assert {c.args for c in scene.available.await_args_list} == {
    (11, requirements.TRANSCRIPTION),
    (12, requirements.OCR),
  }
  if available:
    assert scene.asr_calls == [11, 11] and scene.ocr_calls == [12] * len(scene.frames)
    assert result == VideoFaithfulText(
      transcript="[00:01] spoken\n[00:09] spoken",
      text="[00:00] Flight plan\n[00:03] Launch window",
    )
  else:
    assert result == VideoFaithfulText()
    assert not scene.asr_calls and not scene.ocr_calls and not scene.frame_extractions


@pytest.fixture
def lookup(scene, monkeypatch):
  scene.config = VideoResolverConfig.model_validate(
    {"transcript_model": 11, "text_model": 12, "subtitle_lookup": _LOOKUP}
  )
  provider = Mock(lookup=AsyncMock())
  monkeypatch.setattr(
    video_faithful, "OpenSubtitlesLookupProvider", lambda config: provider
  )
  return provider.lookup


async def test_public_hash_match_preserves_provenance_and_does_not_suppress_asr(
  scene, lookup
):
  lookup.return_value = SubtitleLookupMatch(
    cues=(SubtitleCue(4000, 7000, "Linked subtitle"),),
    match_method="moviehash",
    external_file_id=9,
    language="en",
    release="Public edition",
    moviehash="0000000000020000",
    subtitle_end_ms=7000,
    video_duration_ms=10000,
  )
  scene.fail_asr = {b"a", b"b"}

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
  seed_relation(scene.root.id, subtitle.block_id, scene.writes[0][0])
  index = await scene.resolver.get_faithful_text_channels(materialize_missing=False)
  assert index.channels[0].block_id == explicit.id
  assert index.channels[0].source == "confirmed"
  lookup.assert_awaited_once()
  assert scene.writes[0][0].startswith("subtitle:external:v1:")


@pytest.mark.parametrize("refresh", [False, True])
async def test_read_only_reads_latest_materialized_children(scene, monkeypatch, refresh):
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

  result = await scene.resolver.get_faithful_text(
    refresh=refresh, materialize_missing=False, include_transcript_with_subtitle=True
  )
  assert result == VideoFaithfulText(
    subtitle="Latest caption", transcript="Stored transcript", text="Stored OCR"
  )
  assert (
    not scene.inspections
    and not scene.frame_extractions
    and not scene.available.await_count
  )
  assert not scene.writes


@pytest.mark.parametrize(
  ("refresh", "include", "with_asr"),
  [(False, False, False), (False, True, True), (True, False, True)],
)
async def test_embedded_subtitle_controls_asr_but_not_ocr(
  scene, refresh, include, with_asr
):
  scene.solved = replace(scene.solved, subtitle_cues=(SubtitleCue(0, 2000, "Embedded"),))
  result = await scene.resolver.get_faithful_text(
    refresh=refresh, include_transcript_with_subtitle=include
  )
  assert result.subtitle == "[00:00] Embedded"
  assert result.text == "[00:00] Flight plan\n[00:03] Launch window"
  assert (result.transcript is not None) == bool(scene.asr_calls) == with_asr
  await scene.resolver.get_faithful_text()
  assert scene.asr_calls == ([11, 11] if with_asr else [])
  assert scene.ocr_calls == [12] * len(scene.frames)


@pytest.mark.parametrize("removed", [False, True])
async def test_provider_result_cannot_attach_to_stale_video(scene, monkeypatch, removed):
  resolver = scene.resolver

  async def change_video_during_transcription(*args, **kwargs):
    if not scene.asr_calls:
      if removed:
        await BlockService.delete(scene.root.id)
      else:
        await BlockService.edit_block(scene.root.id, content="New version.mp4")
    return await scene.transcribe(*args, **kwargs)

  monkeypatch.setattr(AIManager, "transcribe", change_video_during_transcription)
  await resolver.get_faithful_text(refresh=True)
  assert scene.asr_calls and not scene.writes


async def test_refresh_appends_changed_text_and_preserves_empty_or_unchanged_roles(scene):
  scene.solved = replace(
    scene.solved, subtitle_cues=(SubtitleCue(0, 1000, "Changed caption"),)
  )
  original = scene.seed_child("subtitle", "Original caption")
  old_transcript = scene.seed_child("transcript", "[00:01] spoken\n[00:09] spoken")
  old_ocr = scene.seed_child("text", "Original OCR")
  scene.ocr_text_override = "No text."
  resolver = scene.resolver

  result = await resolver.get_faithful_text(refresh=True)
  assert result == VideoFaithfulText(
    subtitle="[00:00] Changed caption",
    transcript=old_transcript.content,
    text=old_ocr.content,
  )
  [(role, new)] = scene.writes
  assert role == "subtitle" and new.id != original.id
  previous = read_block(original.id)
  assert previous is not None and previous.content == "Original caption"
  assert await resolver.get_faithful_text(materialize_missing=False) == result
  assert await resolver.get_faithful_text(refresh=True) == result
  assert len(scene.writes) == 1


async def test_ocr_and_visual_sampling_share_deduplicated_keyframes(scene, monkeypatch):
  content = _make_video(colors=(12, 12, 210, 212, 12, 12))
  scene.solved = video._inspect_video(content)
  scene.config = VideoResolverConfig(text_model=12)

  extract = Mock(wraps=extract_keyframes)
  ocr = AsyncMock(side_effect=[OCRResult(text=f"Caption {i}") for i in range(1, 4)])
  monkeypatch.setattr(video_faithful, "extract_keyframes", extract)
  monkeypatch.setattr(AIManager, "ocr", ocr)
  result = await scene.resolver.prepare_for_interpretation(include_keyframes=True)
  assert result.solved == scene.solved and result.title_hint == "Briefing.mp4"
  assert [frame.timestamp_ms for frame in result.keyframes] == [0, 2000, 4000]
  assert scene.inspections == 1
  extract.assert_called_once_with(content)
  assert [c.args[1].data for c in ocr.await_args_list] == [f.data for f in result.keyframes]
  assert (
    result.faithful_text.text == "[00:00] Caption 1\n[00:02] Caption 2\n[00:04] Caption 3"
  )


async def test_lexical_uses_faithful_pipeline_without_inline_child_text(scene):
  scene.solved = replace(
    scene.solved, subtitle_cues=(SubtitleCue(0, 1000, "Embedded"),), subtitles=("Embedded",)
  )
  scene.seed_child("subtitle", _SRT, resolver="core.file.v1")
  resolver = scene.resolver
  lexical = await resolver.get_text(context="lexical", refresh=True)
  assert "video" in lexical and "width: 30" in lexical
  assert "Linked subtitle" not in lexical and "Flight plan" not in lexical
  result = await resolver.get_faithful_text(materialize_missing=False)
  assert result.subtitle == "[00:04] Linked subtitle"
  assert result.text == "[00:00] Flight plan\n[00:03] Launch window"
  assert result.transcript == "[00:01] spoken\n[00:09] spoken"
  assert scene.inspections == scene.frame_extractions == 1
  assert await resolver.get_text(context="lexical") == lexical
  assert len(scene.writes) == 3


async def test_read_only_hydrates_storage_backed_text_child_without_reading_video(
  scene, monkeypatch
):
  stored = scene.seed_child("subtitle", "blob-pointer", storage=-4)
  hydrated = []

  async def hydrate(block, *, refresh=False):
    del refresh
    assert block.id == stored.id
    hydrated.append(block.id)
    return "Stored subtitle from blob"

  monkeypatch.setattr(BlockModel, "get_hydrated_content", hydrate)
  result = await scene.resolver.get_faithful_text(materialize_missing=False)
  assert result == VideoFaithfulText(subtitle="Stored subtitle from blob")
  assert hydrated == [stored.id]
  assert not scene.inspections and not scene.writes


async def test_direct_subtitle_file_edge_is_parsed_and_materialized(scene):
  scene.solved = replace(scene.solved, subtitle_cues=(SubtitleCue(0, 2000, "Embedded"),))
  source = scene.seed_child("subtitle", _SRT, resolver="core.file.v1")
  result = await scene.resolver.get_faithful_text()
  assert result.subtitle == "[00:04] Linked subtitle"
  content, child = scene.writes[0]
  assert content.startswith("subtitle:linked:v1:")
  view = await scene.resolver.get_faithful_text_channels()
  assert view.channels[0].source == "linked_subtitle"
  assert view.channels[0].block_id == child.id
  assert view.channels[0].provenance == {
    "source_block_id": source.id,
    "source_updated_at": source.updated_at.isoformat(),
  }
  assert sum(role.startswith("subtitle:") for role, _ in scene.writes) == 1
  assert not scene.asr_calls

  await BlockService.edit_block(source.id, content=_SRT.replace("Linked", "Updated"))
  assert (await scene.resolver.get_faithful_text()).subtitle == "[00:04] Updated subtitle"
  (link,) = read_relations(source.id, content="subtitle")
  assert link.id is not None
  await RelationService.delete(link.id)
  readonly = await scene.resolver.get_faithful_text(materialize_missing=False)
  assert readonly.subtitle is None
  other = scene.seed_child("subtitle", _SRT, resolver="core.file.v1")
  new = (await scene.resolver.get_faithful_text_channels()).channels[0]
  assert new.block_id != child.id and new.provenance["source_block_id"] == other.id


async def test_projected_channels_use_persisted_identity(scene):
  source = "  hello world\n[00:00:01.000] second line\n"
  child = scene.seed_child("subtitle", source)
  scene.config = VideoResolverConfig(text_model=12)
  scene.ocr_text_override = "OCR"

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
  assert index == await scene.resolver.get_faithful_text_channels(materialize_missing=False)


@pytest.mark.parametrize("direct", [True, False])
async def test_non_subtitle_edges_do_not_supply_subtitles_or_parent_title(scene, direct):
  scene.root.content = "storage pointer"
  parent, caption = seed_block_ids(
    ['{"title":"Wrong title"}', BlockForm(resolver="core.file.v1", content=_SRT)]
  )
  seed_relation(parent, scene.root.id, "attachment")
  seed_relation(scene.root.id if direct else parent, caption, "Captions.srt")

  prepared = await scene.resolver.prepare_for_interpretation()
  assert prepared.title_hint is None and prepared.faithful_text.subtitle is None
  assert prepared.faithful_text.transcript


async def test_video_title_prefers_file_metadata_then_newest_usable_title(scene):
  scene.root.storage = -4
  scene.root.content = FileMetadata(filename="Owned name.mp4").wrap("opaque")
  scene.seed_child("title", "Earlier title")
  scene.seed_child("FILE NAME", "Sintel")
  assert (await scene.resolver.prepare_for_interpretation()).title_hint == "Owned name.mp4"

  scene.root.content = "opaque"
  generic = scene.seed_child("title", "opaque", resolver="core.file.v1", storage=-4)
  with TestSession.begin() as db:
    for _ in range(20):
      seed_relation(scene.root.id, generic.id, "title", db)
  scene.seed_child("attachment", "Unrelated.mp4")
  assert (await scene.resolver.prepare_for_interpretation()).title_hint == "Sintel"


async def test_partial_channels_retry_and_keep_complete_precedence(
  scene, lookup, monkeypatch
):
  scene.root.content = "storage pointer"
  scene.seed_child("Title", '{"title":"Launch briefing"}')
  scene.fail_asr = {b"a"}
  scene.fail_ocr = {b"\x00"}
  lookup.side_effect = RuntimeError("fake-password")
  warning = Mock()
  monkeypatch.setattr(video_faithful.LOGGER, "warning", warning)

  initial = await scene.resolver.get_faithful_text_channels()
  lookup.assert_awaited_once_with(
    scene.solved.content, query="Launch briefing", video_duration_ms=125_000
  )
  assert {c.kwargs["extra"]["channel"] for c in warning.call_args_list} == {
    "public_subtitle",
    "transcript_chunk",
    "ocr_frame",
  }
  assert "fake-password" not in str(warning.call_args_list)
  assert await scene.resolver.get_faithful_text(
    materialize_missing=False
  ) == VideoFaithfulText(
    transcript="[00:09] spoken", text="[00:01] Flight plan\n[00:03] Launch window"
  )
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
  assert all(channel.complete and channel.coverage is None for channel in complete.channels)
  assert [role for role, _ in scene.writes[-2:]] == ["transcript", "text"]
  for role, _ in scene.writes[:2]:
    scene.seed_child(role, "Newer partial")
  assert (
    await scene.resolver.get_faithful_text_channels(materialize_missing=False) == complete
  )


async def test_malformed_relation_and_blank_child_never_shadow_valid_channel(scene):
  scene.config = VideoResolverConfig()
  scene.seed_child(
    'subtitle:external:v1:{"external_file_id":7,"match_method":"moviehash","provider":"opensubtitles"}',
    "[00:01] External cue",
  )
  scene.seed_child("subtitle", "   ")
  scene.seed_child("subtitle:external:v1:not-json", "[00:02] Corrupted")

  channels = await scene.resolver.get_faithful_text_channels(materialize_missing=False)
  assert len(channels.channels) == 1
  assert channels.channels[0].source == "external_lookup"
  assert (await scene.resolver.get_faithful_text(materialize_missing=False)).subtitle == (
    "[00:01] External cue"
  )


@pytest.mark.parametrize(
  ("text_model", "text", "fail_first", "expected_status"),
  [
    (None, "", False, "unconfigured"),
    (20, "", False, "no_visible_text"),
    (20, "Detected title", False, "extracted"),
    (20, "Detected title", True, "partial"),
    (20, "", True, "failed"),
  ],
)
async def test_prepare_for_interpretation_reports_sampling_and_ocr_status(
  scene, text_model, text, fail_first, expected_status
):
  scene.config = VideoResolverConfig(text_model=text_model)
  scene.ocr_text_override = text
  if fail_first:
    scene.fail_ocr.add(scene.frames[0].data)

  prepared = await scene.resolver.prepare_for_interpretation(include_keyframes=True)
  assert prepared.sampled_keyframe_count == len(scene.frames)
  assert len(prepared.keyframes) == 6
  assert prepared.ocr_status == expected_status
  if expected_status == "extracted":
    reused = await scene.resolver.prepare_for_interpretation(include_keyframes=True)
    assert reused.sampled_keyframe_count == len(scene.frames)
    assert reused.ocr_status == "reused"


@pytest.mark.parametrize("stage", ["inspection", "keyframes"])
async def test_extraction_failure_preserves_subtitles_and_reports_ocr_failure(
  scene, monkeypatch, stage
):
  scene.config = VideoResolverConfig(text_model=20)
  scene.seed_child("subtitle", "[00:01] Fallback subtitle")
  if stage == "inspection":
    failure = AsyncMock(side_effect=RuntimeError("storage unavailable"))
    monkeypatch.setattr(VideoResolver, "get_solved_content", failure)
  else:
    failure = Mock(side_effect=RuntimeError("codec unavailable"))
    monkeypatch.setattr(video_faithful, "extract_keyframes", failure)
  prepared = await scene.resolver.prepare_for_interpretation(include_keyframes=True)
  failure.assert_called_once()
  assert prepared.faithful_text.subtitle == "[00:01] Fallback subtitle"
  assert prepared.sampled_keyframe_count == 0 and prepared.ocr_status == "failed"
