"""Real PostgreSQL, media decoding, Job lifecycle, Agent Tool, and lexical recall."""

import json
from pathlib import Path

import pytest
import sqlalchemy

from inkcre_core.business.ai import AIManager, AlibabaModelStudioDialect
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import (
  AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE,
  EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE,
  RECORD_VIDEO_ORGANIZATION_TOOL,
  VIDEO_ORGANIZATION_CONFIG_KEY,
  VIDEO_ORGANIZATION_CONFIG_SCHEMA,
  VideoOrganizationBehaviorResolver,
  register_core_organization_behaviors,
  video_evidence,
)
from inkcre_core.business.organization_media import (
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  MEDIA_INTERPRETATION_JOB_TYPE,
)
import inkcre_core.business.organization_job  # noqa: F401
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  AssistantMessage,
  ChatCapability,
  ImageContentPart,
  OCRCapability,
  OCRResult,
  TextContentPart,
  ToolCall,
  ToolResultMessage,
  TranscriptionCapability,
  TranscriptionResult,
  UserMessage,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.schemas.organization import VideoOrganizationRequest
from inkcre_core.schemas.organization_behavior import VideoOrganizationConfig
from inkcre_core.business.info_base.resolver.video_media import SubtitleCue
from tests.database import TestSession, read_relations, seed_block, seed_relation


pytestmark = pytest.mark.database
_SUBTITLE = "Flight software integration rehearsal"
_TRANSCRIPT = "The telemetry handoff starts after orbital checkout."
_OCR = "Guidance console clearance"
_INTERPRETATION = "Reviewed launch readiness briefing"


def _reset_graph():
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text(
        "TRUNCATE TABLE inkcre.block_lexical_records, inkcre.jobs, inkcre.crons, "
        "inkcre.relations, inkcre.blocks, inkcre.storage_blobs CASCADE"
      )
    )
    db.commit()


@pytest.fixture
def isolated_video_graph():
  keys = (VIDEO_ORGANIZATION_CONFIG_KEY, MEDIA_INTERPRETATION_CONFIG_KEY)
  with TestSession() as db:
    backup = []
    for key in keys:
      if (row := db.get(DeploymentConfigModel, key)) is not None:
        backup.append(row.model_dump())
        db.delete(row)
    db.commit()
  _reset_graph()
  try:
    yield
  finally:
    _reset_graph()
    with TestSession() as db:
      for key in keys:
        row = db.get(DeploymentConfigModel, key)
        if row is not None:
          db.delete(row)
      db.flush()
      db.add_all(DeploymentConfigModel.model_validate(value) for value in backup)
      db.commit()


async def _store_video(data: bytes) -> int:
  async with graph_uow() as uow:
    storage = StorageManager.from_record(await uow.storage.get(-4))
    assert isinstance(storage, WritableStorage)
    pointer = await storage.create_content(data, uow.storage)
    block = await uow.blocks.create(
      BlockForm(resolver="core.video.v1", storage=-4, content=pointer)
    )
    assert block.id is not None
    return block.id


async def _children(block: int, role: str):
  async with graph_uow() as uow:
    rows = await uow.relations.get_outgoing_blocks((block,), role)
  return tuple(child for _, child in sorted(rows, key=lambda row: row[0].id or 0))


async def _execute_job(job_type: str, parameters: dict) -> JobModel:
  job = await JobManager.create(job_type, parameters)
  assert job.id is not None
  assert await JobManager.run(job.id)
  with TestSession() as db:
    persisted = db.get(JobModel, job.id)
    assert persisted is not None
    assert persisted.status == JobStatus.FINISHED, persisted
  return persisted


@pytest.fixture
def configured_video_agent(async_runner, isolated_video_graph):
  register_core_resolvers()
  register_core_organization_behaviors()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  async_runner.run(AIManager.sync_dialects_async())
  with TestSession() as db:
    provider = AIProviderModel(
      name="Video Organization test provider",
      dialect="core.alibaba-model-studio.v1",
      config={"api_key": "offline-ai-test-key"},
    )
    db.add(provider)
    db.flush()
    assert provider.id is not None
    model = AIModelModel(
      provider=provider.id,
      native_model_id="offline-video",
      capabilities=(
        ChatCapability(
          input_modalities=("text", "image", "video"),
          output_modalities=("text",),
          features=("tool_calling",),
        ),
        TranscriptionCapability(input_modalities=("audio",), output_modalities=("text",)),
        OCRCapability(input_modalities=("image",), output_modalities=("text",)),
      ),
    )
    db.add(model)
    db.flush()
    assert model.id is not None
    agent = AgentDefinitionModel(
      name="Video Organization test Agent",
      model=model.id,
      system_prompt="Record grounded video interpretations.",
      tools=(RECORD_VIDEO_ORGANIZATION_TOOL,),
      max_model_calls_per_turn=2,
    )
    db.add(agent)
    db.commit()
    assert agent.id is not None
  try:
    yield agent.id, model.id
  finally:
    with TestSession() as db:
      db.delete(agent)
      db.flush()
      db.delete(model)
      db.flush()
      db.delete(provider)
      db.commit()


def test_video_organization_jobs_revisions_and_lexical_recall(
  async_runner, job_execution, configured_video_agent, monkeypatch, semantic_content_assets
):
  agent_id, model_id = configured_video_agent
  silent = (semantic_content_assets / "video.mp4").read_bytes()
  embedded = (semantic_content_assets / "video-subtitled.mkv").read_bytes()
  # A synthetic spoken sentence muxed with a plain video track, without subtitles.
  spoken = (Path(__file__).parent / "fixtures" / "spoken-video.mp4").read_bytes()
  chat_calls = []
  asr_calls = []
  lookup_calls = []
  ocr_text = _OCR

  async def chat(self, config, native_model_id, messages, tools, tool_choice):  # noqa: PLR0913
    assert native_model_id == "offline-video"
    assert {tool.id for tool in tools} == {RECORD_VIDEO_ORGANIZATION_TOOL}
    if isinstance(result := messages[-1], ToolResultMessage):
      assert not result.results[0].is_error
      return AssistantMessage(content="Saved.")
    message = messages[-1]
    assert isinstance(message, UserMessage)
    text, *images = message.content
    assert isinstance(text, TextContentPart)
    assert images and all(isinstance(part, ImageContentPart) for part in images)
    data = json.loads(text.text)
    block = data["video_block"]["id"]
    chat_calls.append((block, data["evidence"]["channels_used"]))
    previous = data.get("previous_interpretation_block_id")
    version = "Revised" if previous is not None else "Initial"
    return AssistantMessage(
      tool_calls=(
        ToolCall(
          id=f"organize-{block}",
          tool=RECORD_VIDEO_ORGANIZATION_TOOL,
          arguments={
            "video_block_id": block,
            "markdown": f"# {_INTERPRETATION}\n\n{version} from observed evidence.",
            "previous_interpretation_block_id": previous,
          },
        ),
      )
    )

  async def transcribe(self, config, native_model_id, audio, **options):
    assert audio.mime_type in {"audio/mpeg", "audio/wav"} and audio.data
    asr_calls.append(native_model_id)
    return TranscriptionResult(text=_TRANSCRIPT)

  async def ocr(self, config, native_model_id, image, **options):
    assert native_model_id == "offline-video"
    assert image.mime_type == "image/jpeg" and image.data.startswith(b"\xff\xd8")
    return OCRResult(text=ocr_text)

  class Lookup:
    def __init__(self, config):
      assert config.api_key.get_secret_value() == "offline-subtitle-key"
      assert config.password.get_secret_value() == "offline-subtitle-password"

    async def lookup(self, data, *, query, video_duration_ms):
      lookup_calls.append(data)
      return (SubtitleCue(0, 1000, "Matched public caption"),) if data == silent else ()

  monkeypatch.setattr(AlibabaModelStudioDialect, "chat", chat)
  monkeypatch.setattr(AlibabaModelStudioDialect, "transcribe", transcribe)
  monkeypatch.setattr(AlibabaModelStudioDialect, "ocr", ocr)
  monkeypatch.setattr(video_evidence, "OpenSubtitlesLookupProvider", Lookup)

  async def journey():
    nonlocal ocr_text
    await JobManager.sync_job_types()
    with TestSession() as db:
      explicit_type = db.get(JobTypeModel, EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE)
      assert explicit_type is not None
      assert explicit_type.parameters_schema == VideoOrganizationRequest.model_json_schema()
      assert db.get(JobTypeModel, AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE) is not None

    assert not await VideoOrganizationBehaviorResolver.can_run_automatic()
    await DeploymentConfigService.replace(
      VIDEO_ORGANIZATION_CONFIG_KEY,
      VIDEO_ORGANIZATION_CONFIG_SCHEMA,
      {
        "agent": agent_id,
        "asr_model": model_id,
        "ocr_model": model_id,
        "subtitle_lookup": {
          "api_key": "offline-subtitle-key",
          "username": "offline",
          "password": "offline-subtitle-password",
        },
      },
    )
    restored = await DeploymentConfigService.get(VIDEO_ORGANIZATION_CONFIG_KEY)
    assert (
      isinstance(restored, VideoOrganizationConfig) and restored.subtitle_lookup is not None
    )
    assert restored.subtitle_lookup.api_key.get_secret_value() == "offline-subtitle-key"
    assert await VideoOrganizationBehaviorResolver.can_run_automatic()

    subtitled_id, spoken_id, linked_id = [
      await _store_video(data) for data in (embedded, spoken, silent)
    ]
    parent = seed_block(
      BlockForm(resolver="core.text.v1", content='{"title":"Recovery drill"}')
    )
    srt = seed_block(
      BlockForm(
        resolver="core.text.v1",
        content="1\n00:00:01,000 --> 00:00:02,000\nIndependent sibling cue",
      )
    )
    assert parent.id is not None and srt.id is not None
    seed_relation(parent.id, linked_id, "attachment")
    seed_relation(parent.id, srt.id, "Recovery drill.srt")

    for video_id in (subtitled_id, spoken_id, linked_id):
      await _execute_job(EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": video_id})
    assert [block for block, _ in chat_calls] == [subtitled_id, spoken_id, linked_id]
    assert asr_calls == ["offline-video"]
    assert lookup_calls == [spoken]
    assert _SUBTITLE in (await _children(subtitled_id, "subtitle"))[0].content
    assert _TRANSCRIPT in (await _children(spoken_id, "transcript"))[0].content
    assert "Independent sibling cue" in (await _children(linked_id, "subtitle"))[0].content
    (old,) = await _children(subtitled_id, "interpretation")
    assert old.resolver == "core.markdown.v1" and old.id is not None
    (old_ocr,) = await _children(subtitled_id, "text")
    replay = await VideoOrganizationBehaviorResolver.record_video_organization(
      subtitled_id, old.content
    )
    assert replay.interpretation_block_id == old.id
    assert not replay.interpretation_created and not replay.interpretation.created
    with pytest.raises(ValueError, match="linked from this video"):
      await VideoOrganizationBehaviorResolver.record_video_organization(
        spoken_id, "# Wrong", old.id
      )

    fallback = [await _store_video(silent) for _ in range(3)]
    marked = await _store_video(silent)
    await VideoOrganizationBehaviorResolver.record_candidate(marked)
    await _execute_job(AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE, {"max_seeds": 3})
    assert [block for block, _ in chat_calls[3:]] == [marked, *fallback[:2]]
    assert not await _children(fallback[2], "interpretation")
    assert "Matched public caption" in (await _children(marked, "subtitle"))[0].content

    await _execute_job(AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE, {"max_seeds": 3})
    assert [block for block, _ in chat_calls[6:]] == [fallback[2]]
    await _execute_job(AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE, {"max_seeds": 3})
    assert len(chat_calls) == 7

    await DeploymentConfigService.replace(
      MEDIA_INTERPRETATION_CONFIG_KEY,
      MEDIA_INTERPRETATION_CONFIG_SCHEMA,
      {"image_agent": agent_id, "audio_agent": agent_id, "video_agent": agent_id},
    )
    media_job = await _execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    assert media_job.state["selected"] == 0
    assert len(chat_calls) == 7

    ocr_text = "Revised payload label"
    await _execute_job(
      EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": subtitled_id, "recompute": True}
    )
    first, revised = await _children(subtitled_id, "interpretation")
    new_ocr = (await _children(subtitled_id, "text"))[-1]
    assert (
      first.id == old.id and revised.id != old.id and revised.resolver == "core.markdown.v1"
    )
    assert [
      edge.to_ for edge in read_relations(old.id, include_in=False, content="edited")
    ] == [revised.id]
    assert new_ocr.id != old_ocr.id and ocr_text in new_ocr.content
    assert len(await _children(subtitled_id, "subtitle")) == 1
    assert len(await _children(subtitled_id, "text")) == 2

    maintenance = await LexicalRetrievalManager.maintain()
    assert maintenance.failed == 0 and maintenance.unavailable == 0
    for query, child_id in (
      (_SUBTITLE, (await _children(subtitled_id, "subtitle"))[0].id),
      (_TRANSCRIPT, (await _children(spoken_id, "transcript"))[0].id),
      (_OCR, old_ocr.id),
      (ocr_text, new_ocr.id),
      (_INTERPRETATION, revised.id),
    ):
      result = await LexicalRetrievalManager.retrieve_local(query)
      assert child_id in {match.block.id for match in result.matches}
      assert subtitled_id not in {match.block.id for match in result.matches}

  async_runner.run(journey())
