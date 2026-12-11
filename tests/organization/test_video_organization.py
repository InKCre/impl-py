"""Offline video evidence, configuration, and Peer protocol contracts."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pydantic
import pytest

from app.routes.deployment_config import ROUTER as CONFIG_ROUTER
from app.routes.organization import PEER_INBOUNDS, ROUTER
from inkcre_core.business import deployment_config
from inkcre_core.business.agent import AgentManager
from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import VideoResolver, register_core_resolvers
from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupProvider,
)
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VideoResolverConfig,
  VideoSolvedContent,
)
from inkcre_core.business.info_base.resolver.video_media import (
  AudioChunk,
  SubtitleCue,
  VideoKeyframe,
)
from inkcre_core.business.organization import (
  VIDEO_ORGANIZATION_CAPABILITY,
  VIDEO_ORGANIZATION_CONFIG_KEY,
  VIDEO_ORGANIZATION_CONFIG_SCHEMA,
  OrganizationDelegationError,
  VideoOrganizationBehaviorResolver,
  video_evidence,
  video_organization,
)
from inkcre_core.business.organization import jobs as video_organization_jobs
from inkcre_core.business.peer import PeerManager
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID
from inkcre_core.schemas.ai import (
  AudioContentPart,
  ImageContentPart,
  OCRResult,
  TextContentPart,
  TranscriptionResult,
  TranscriptionSegment,
  UserMessage,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.organization_behavior import (
  OpenSubtitlesLookupConfig,
  VideoOrganizationConfig,
)
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, CorePeerConfig


_LOOKUP = {"api_key": "fake-subtitle-key", "username": "user", "password": "fake-password"}
_SRT = "1\n00:00:04,000 --> 00:00:07,000\nLinked subtitle\n"
_CONFIG_KEY = VIDEO_ORGANIZATION_CONFIG_KEY
_CONFIG_SCHEMA = VIDEO_ORGANIZATION_CONFIG_SCHEMA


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
        "agent": 3,
        "subtitle_lookup": _LOOKUP,
      },
    )
    await DeploymentConfigService.patch(_CONFIG_KEY, {"agent": 4})
    restored = await DeploymentConfigService.get(_CONFIG_KEY)
    assert isinstance(restored, VideoOrganizationConfig)
    assert restored.agent == 4 and restored.subtitle_lookup is not None
    assert restored.subtitle_lookup.api_key.get_secret_value() == _LOOKUP["api_key"]
    assert restored.subtitle_lookup.password is not None
    assert restored.subtitle_lookup.password.get_secret_value() == _LOOKUP["password"]
    mask = "**********"
    assert restored.model_dump(mode="json")["subtitle_lookup"]["password"] == mask
    for secret in (_LOOKUP["api_key"], _LOOKUP["password"]):
      assert secret not in repr(restored)
      assert secret not in repr(view)
      assert secret not in repr(rows[_CONFIG_KEY])

  async_runner.run(round_trip())

  invalid = {"subtitle_lookup": {**_LOOKUP, "languages": None}, "agent": 3}
  with pytest.raises(pydantic.ValidationError) as error:
    VideoOrganizationConfig.model_validate(invalid)
  assert _LOOKUP["api_key"] not in str(error.value)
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
  """Offline graph inputs with real Resolver dispatch and evidence acquisition."""

  def __init__(self, monkeypatch):
    self.config = VideoOrganizationConfig(agent=7, asr_model=11, ocr_model=12)
    self.fallback: VideoResolverConfig | None = None
    self.invalid_models: set[int] = set()
    self.has_image_agent = False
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
    self.messages: list[UserMessage] = []
    self.writes: dict[str, str] = {}
    self.asr_calls: list[int] = []
    self.ocr_calls: list[int] = []
    self.requirements: list[tuple[int, AIExecutionRequirement]] = []
    self.inspections = 0
    self.fail_asr: set[bytes] = set()
    self.fail_ocr: set[bytes] = set()

    register_core_resolvers()
    monkeypatch.setattr(video_organization, "graph_uow", self.graph)
    monkeypatch.setattr(video_organization, "materialize_text_child", self.materialize)
    monkeypatch.setattr(video_organization, "run_configured_agent", self.run_agent)
    monkeypatch.setattr(DeploymentConfigService, "get", self.get_config)
    monkeypatch.setattr(
      VideoResolver, "_get_solved_content", lambda _resolver, **kw: self.inspect(**kw)
    )
    monkeypatch.setattr(AgentManager, "can_execute", self.agent_can_execute)
    monkeypatch.setattr(AIManager, "can_execute", self.ai_can_execute)
    monkeypatch.setattr(AIManager, "transcribe", self.transcribe)
    monkeypatch.setattr(AIManager, "ocr", self.ocr)
    monkeypatch.setattr(video_evidence, "extract_audio_chunks", self.extract_audio)
    monkeypatch.setattr(video_evidence, "extract_keyframes", self.extract_frames)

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
        relations=SimpleNamespace(get_endpoint_page=self.get_page),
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

  async def get_config(self, key):
    assert not self.in_transaction
    if key == _CONFIG_KEY:
      return self.config
    assert key == VIDEO_RESOLVER_CONFIG_KEY
    return self.fallback

  async def inspect(self, *, refresh=False, materialize_missing=False):
    assert not self.in_transaction and not materialize_missing
    self.inspections += 1
    return self.solved

  async def agent_can_execute(self, agent, modality):
    assert not self.in_transaction and agent == self.config.agent
    return modality == "text" or self.has_image_agent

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
    return OCRResult(
      text={0: "Flight plan", 1: "Flight plan", 3: "Launch window"}.get(
        part.data[0], "No text."
      )
    )

  async def materialize(self, block, role, text):
    assert not self.in_transaction and block == 1
    self.writes[role] = text

  async def run_agent(self, key, config_type, message):
    assert not self.in_transaction and (key, config_type) == (
      _CONFIG_KEY,
      VideoOrganizationConfig,
    )
    self.messages.append(message)

  def payload(self):
    part = self.messages[-1].content[0]
    assert isinstance(part, TextContentPart)
    return json.loads(part.text)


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
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert scene.writes["subtitle"] == "[00:04] Linked subtitle"
  assert not scene.asr_calls
  assert scene.payload()["evidence"]["subtitle"] == "[00:04] Linked subtitle"


def test_embedded_subtitle_skips_asr_and_ocr_is_independent(scene, async_runner):
  scene.solved = replace(scene.solved, subtitle_cues=(SubtitleCue(5000, 6000, "Embedded"),))
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert scene.writes == {
    "subtitle": "[00:05] Embedded",
    "text": "[00:00] Flight plan\n[00:03] Launch window",
  }
  assert not scene.asr_calls
  assert scene.ocr_calls == [12] * len(scene.frames)
  assert scene.payload()["evidence"]["channels_used"] == ["subtitle", "ocr_text"]
  assert len(scene.messages[0].content) == 1


def test_audio_and_ocr_use_exact_fallback_capabilities(scene, async_runner):
  scene.config = VideoOrganizationConfig(agent=7)
  scene.fallback = VideoResolverConfig(transcript_model=21, text_model=22)
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert scene.asr_calls == [21, 21]
  assert scene.ocr_calls == [22] * len(scene.frames)
  assert scene.requirements == [
    (
      21,
      AIExecutionRequirement("transcription", frozenset({"audio"}), frozenset({"text"})),
    ),
    (22, AIExecutionRequirement("ocr", frozenset({"image"}), frozenset({"text"}))),
  ]
  assert scene.writes["transcript"] == "[00:01] spoken\n[00:09] spoken"
  assert scene.payload()["evidence"]["ocr_text"] == scene.writes["text"]


def test_explicit_model_rejection_never_switches_models(scene, async_runner):
  scene.fallback = VideoResolverConfig(transcript_model=21, text_model=22)
  scene.invalid_models = {11, 12}
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert [model for model, _ in scene.requirements] == [11, 12]
  assert not scene.asr_calls and not scene.ocr_calls and not scene.messages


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
    video_evidence,
    "OpenSubtitlesLookupProvider",
    lambda cfg: OpenSubtitlesLookupProvider(cfg, transport=httpx.MockTransport(handle)),
  )
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert paths == ["/api/v1/subtitles", "/api/v1/login", "/api/v1/download", "/clip.srt"]
  assert scene.writes["subtitle"] == "[00:04] Linked subtitle"
  assert not scene.asr_calls


def test_channel_and_chunk_failures_preserve_remaining_evidence(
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

  monkeypatch.setattr(video_evidence, "OpenSubtitlesLookupProvider", Lookup)
  monkeypatch.setattr(
    video_evidence.LOGGER, "warning", lambda msg, *, extra: warnings.append(extra)
  )
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert scene.payload()["evidence"]["channels_used"] == ["transcript", "ocr_text"]
  assert scene.writes["transcript"] == "[00:09] spoken"
  assert scene.writes["text"] == "[00:01] Flight plan\n[00:03] Launch window"
  assert {row["channel"] for row in warnings} == {
    "public_subtitle",
    "transcript_chunk",
    "ocr_frame",
  }
  assert "fake-password" not in str(warnings)


@pytest.mark.parametrize("image_agent", [False, True])
def test_visual_only_evidence_or_honest_no_op(
  scene, async_runner, monkeypatch, image_agent
):
  scene.solved = replace(scene.solved, has_audio=False)
  scene.invalid_models = {12}
  scene.has_image_agent = image_agent
  events = []
  monkeypatch.setattr(
    video_organization.LOGGER, "info", lambda msg, *, extra: events.append(extra)
  )
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert not scene.writes
  if not image_agent:
    assert not scene.messages
    assert events[0]["outcome"] == "no_evidence"
  else:
    images = scene.messages[0].content[1:]
    assert all(isinstance(part, ImageContentPart) for part in images)
    assert [part.data for part in images if isinstance(part, ImageContentPart)] == [
      bytes([i]) for i in (0, 2, 4, 6, 8, 10)
    ]
    assert scene.payload()["evidence"]["channels_used"] == ["keyframes"]


def test_reuses_faithful_children_then_short_circuits_existing_interpretation(
  scene, async_runner
):
  for id_, role in enumerate(("subtitle", "transcript", "text"), start=2):
    scene.blocks[id_] = BlockModel(
      id=id_, resolver="core.text.v1", content=f"Stored {role}"
    )
    scene.link(1, id_, role)
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert scene.payload()["evidence"]["transcript"] == "Stored transcript"
  assert scene.payload()["evidence"]["ocr_text"] == "Stored text"
  assert not scene.writes and not scene.asr_calls and not scene.ocr_calls
  scene.link(1, 5, "interpretation")
  async_runner.run(VideoOrganizationBehaviorResolver.organize_local(1))
  assert scene.inspections == len(scene.messages) == 1


def test_video_job_profile_matches_registered_handlers():
  for handler in (
    video_organization_jobs.ExplicitVideoOrganizationJobHandler,
    video_organization_jobs.AutomaticVideoOrganizationJobHandler,
  ):
    entry = BUILTIN_JOB_TYPES_BY_ID[handler.type]
    assert entry.parameters_schema == handler.parameters_model.model_json_schema()
    assert entry.default_timeout_seconds == handler.default_timeout_seconds


def test_video_peer_delegation_and_http_inbound(async_runner, monkeypatch):
  local, remote = UUID(int=1), UUID(int=2)
  local_calls = []

  async def organize_local(block, *, recompute=False):
    local_calls.append((block, recompute))

  inbound = next(
    item for item in PEER_INBOUNDS if item.capability == VIDEO_ORGANIZATION_CAPABILITY
  )
  advertised = inbound.advertise(CorePeerConfig(http_public_base_url="http://peer.test"))
  assert advertised is not None and advertised.inbound.protocol == PEER_HTTP_PROTOCOL
  assert advertised.inbound.parameters == {
    "method": "POST",
    "url": "http://peer.test/organization/video",
  }

  app = FastAPI()
  app.include_router(ROUTER)
  client = TestClient(app)
  monkeypatch.setattr(VideoOrganizationBehaviorResolver, "organize_local", organize_local)
  monkeypatch.setattr(PeerManager, "get_current_peer_ref", lambda: local)

  async def delegate(capability, payload, *, route_to_peer):
    assert capability == VIDEO_ORGANIZATION_CAPABILITY and route_to_peer == remote
    assert payload == {"body": {"block": 2, "recompute": True}}
    result = client.post(inbound.path, json=payload["body"])
    assert result.status_code == 204 and result.content == b""
    return {"status": result.status_code}

  monkeypatch.setattr(PeerManager, "delegate", delegate)
  async_runner.run(VideoOrganizationBehaviorResolver.organize(1, route_to_peer=local))
  async_runner.run(
    VideoOrganizationBehaviorResolver.organize(2, recompute=True, route_to_peer=remote)
  )
  assert local_calls == [(1, False), (2, True)]
  assert (
    client.post(inbound.path, json={"block": 3, "route_to_peer": str(remote)}).status_code
    == 422
  )

  async def invalid_response(*args, **kwargs):
    return {"status": 204, "body": None}

  monkeypatch.setattr(PeerManager, "delegate", invalid_response)
  with pytest.raises(OrganizationDelegationError):
    async_runner.run(VideoOrganizationBehaviorResolver.organize(2, route_to_peer=remote))
