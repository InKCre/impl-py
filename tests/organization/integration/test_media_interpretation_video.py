"""Real PostgreSQL, media decoding, Job lifecycle, Agent Tool, and lexical recall."""

import json
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy

from inkcre_core.business.agent import READ_TOOL_OUTPUT_TOOL
from inkcre_core.business.ai import AlibabaModelStudioDialect
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import video_faithful
from inkcre_core.business.info_base.resolver.subtitle_lookup import SubtitleLookupMatch
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_SCHEMA,
  VideoResolverConfig,
)
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  SUBMIT_GRAPH_TOOL,
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  MediaInterpretationBehaviorResolver,
  register_core_organization_behaviors,
)
from inkcre_core.business.organization.jobs import (
  EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE,
  MEDIA_INTERPRETATION_JOB_TYPE,
)
from inkcre_core.business.info_base.resolver.tools import RESOLVER_TOOL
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
  JSONValue,
  TranscriptionCapability,
  TranscriptionResult,
  UserMessage,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockForm, FileMetadata
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.schemas.organization import MediaInterpretationRequest
from inkcre_core.business.info_base.resolver.video_media import SubtitleCue
from tests.database import TestSession, read_relations, seed_block, seed_relation


pytestmark = pytest.mark.database
_SUBTITLE = "Flight software integration rehearsal"
_TRANSCRIPT = "The telemetry handoff starts after orbital checkout."
_OCR = "Guidance console clearance"
_INTERPRETATION = "Reviewed launch readiness briefing"
_OPENING = "Bridge load monitoring"
_TAIL = "Final decision: authorize QUARTZ-LANTERN"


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
  keys = (
    VIDEO_RESOLVER_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_KEY,
  )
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


async def _store_file(
  data: bytes, *, resolver: str = "core.file.v1", filename: str | None = None
):
  async with graph_uow() as uow:
    storage = StorageManager.from_record(await uow.storage.get(-4))
    assert isinstance(storage, WritableStorage)
    pointer = await storage.create_content(data, uow.storage)
    content = FileMetadata(filename=filename).wrap(pointer) if filename else pointer
    block = await uow.blocks.create(
      BlockForm(resolver=resolver, storage=-4, content=content)
    )
    assert block.id is not None
    return block


async def _store_video(data: bytes, *, filename: str | None = None) -> int:
  block = await _store_file(data, resolver="core.video.v1", filename=filename)
  assert block.id is not None
  return block.id


async def _children(block: int, role: str):
  async with graph_uow() as uow:
    rows = await uow.relations.get_outgoing_blocks(
      (block,), role, include_prefixed=role in {"subtitle", "transcript", "text"}
    )
  return tuple(
    child
    for _, child in sorted(rows, key=lambda row: row[0].id or 0)
    if role != "subtitle" or child.resolver == "core.text.v1"
  )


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
  with TestSession() as db:
    provider = AIProviderModel(
      name="Media Interpretation test provider",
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
          input_modalities=("text", "image"),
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
      name="Media Interpretation test Agent",
      model=model.id,
      system_prompt="Record grounded video interpretations.",
      tools=(RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL),
      max_model_calls_per_turn=8,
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


def test_video_interpretation_jobs_revisions_and_lexical_recall(
  async_runner, job_execution, configured_video_agent, monkeypatch, semantic_content_assets
):
  agent_id, model_id = configured_video_agent
  silent = (semantic_content_assets / "video.mp4").read_bytes()
  embedded = (semantic_content_assets / "video-subtitled.mkv").read_bytes()
  # A synthetic spoken sentence muxed with a plain video track, without subtitles.
  spoken = (Path(__file__).parent / "fixtures" / "spoken-video.mp4").read_bytes()
  chat_calls = []
  video_contexts = {}
  read_pages: list[dict[str, Any]] = []
  asr_calls = []
  lookup_calls = []
  ocr_text = _OCR

  async def chat(self, config, native_model_id, messages, tools, tool_choice):  # noqa: PLR0913
    assert native_model_id == "offline-video"
    base_tools = {RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL}
    tool_ids = {tool.id for tool in tools}
    assert base_tools <= tool_ids
    initial = next(message for message in messages if isinstance(message, UserMessage))
    text, *images = initial.content
    assert isinstance(text, TextContentPart)
    assert images and all(isinstance(part, ImageContentPart) for part in images)
    data = json.loads(text.text)
    block = data["focal_block"]["id"]
    channels = data["faithful_text_channels"]
    previous = data.get("previous_interpretation_block_id")
    last = messages[-1]

    def call(tool, **arguments):
      return AssistantMessage(
        tool_calls=(ToolCall(id=f"{tool}-{len(messages)}", tool=tool, arguments=arguments),)
      )

    def read_channel(channel_id):
      return call(
        RESOLVER_TOOL,
        action="invoke",
        calls=[{"block_id": channel_id, "method": "get_text"}],
      )

    def draft(suffix=""):
      version = "Revised" if previous is not None else "Initial"
      return call(
        DRAFT_GRAPH_TOOL,
        resolver_type="core.markdown.v1",
        input={
          "text": f"# {_INTERPRETATION}\n\n{version} from the video channels. {suffix}"
        },
      )

    if isinstance(last, UserMessage):
      chat_calls.append((block, [channel["role"] for channel in channels]))
      video_contexts[block] = data
      if long_channel := next(
        (channel for channel in channels if channel["total_chars"] > 12_000), None
      ):
        return read_channel(long_channel["block_id"])
      return draft()

    assert isinstance(last, ToolResultMessage)
    result = last.results[0]
    assert not result.is_error
    if result.tool_call_id.startswith("resolver-"):
      assert isinstance(result.content, dict)
      assert result.content.get("truncated") is True
      assert _OPENING in str(result.content["content"])
      assert _TAIL not in str(result.content["content"])
      read_pages.append(result.content)
      return call(
        READ_TOOL_OUTPUT_TOOL,
        output_id=result.content["output_id"],
        offset=result.content["next_offset"],
      )
    if result.tool_call_id.startswith(f"{READ_TOOL_OUTPUT_TOOL}-"):
      assert isinstance(result.content, dict)
      read_pages.append(result.content)
      if result.content.get("has_more"):
        return call(
          READ_TOOL_OUTPUT_TOOL,
          output_id=result.content["output_id"],
          offset=result.content["next_offset"],
        )
      assert _TAIL in str(result.content["content"])
      return draft(f"{_OPENING}. {_TAIL}.")
    if result.tool_call_id.startswith("draft_graph-"):
      assert isinstance(result.content, dict)
      graph = dict(result.content)
      relations = cast(list[JSONValue], graph["relations"])
      blocks = cast(list[JSONValue], graph["blocks"])
      blocks.append(
        {"id": -2, "resolver": "core.markdown.v1", "content": "# Orbital checkout"}
      )
      relations.extend(
        (
          {"from_block_id": block, "to_block_id": -1, "content": "interpretation"},
          {"from_block_id": -1, "to_block_id": -2, "content": "discusses"},
        )
      )
      if previous is not None:
        relations.append(
          {"from_block_id": previous, "to_block_id": -1, "content": "edited"}
        )
      return call(SUBMIT_GRAPH_TOOL, graph=graph)
    assert result.tool_call_id.startswith("submit_graph-")
    return AssistantMessage(content="Saved.")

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
      if data not in (silent, spoken):
        return None
      return SubtitleLookupMatch(
        cues=(SubtitleCue(0, 1000, "Matched public caption"),),
        match_method="title_query",
        external_file_id=7,
        language="en",
        query=query,
        video_duration_ms=video_duration_ms,
      )

  monkeypatch.setattr(AlibabaModelStudioDialect, "chat", chat)
  monkeypatch.setattr(AlibabaModelStudioDialect, "transcribe", transcribe)
  monkeypatch.setattr(AlibabaModelStudioDialect, "ocr", ocr)
  monkeypatch.setattr(video_faithful, "OpenSubtitlesLookupProvider", Lookup)

  async def journey():
    nonlocal ocr_text
    await JobManager.sync_job_types()
    with TestSession() as db:
      explicit_type = db.get(JobTypeModel, EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE)
      assert explicit_type is not None
      assert (
        explicit_type.parameters_schema == MediaInterpretationRequest.model_json_schema()
      )
      assert db.get(JobTypeModel, MEDIA_INTERPRETATION_JOB_TYPE) is not None

    assert not await MediaInterpretationBehaviorResolver.can_handle_automatic()
    await DeploymentConfigService.replace(
      MEDIA_INTERPRETATION_CONFIG_KEY,
      MEDIA_INTERPRETATION_CONFIG_SCHEMA,
      {"image_agent": agent_id, "audio_agent": agent_id, "video_agent": agent_id},
    )
    await DeploymentConfigService.replace(
      VIDEO_RESOLVER_CONFIG_KEY,
      VIDEO_RESOLVER_CONFIG_SCHEMA,
      {
        "transcript_model": model_id,
        "text_model": model_id,
        "subtitle_lookup": {
          "api_key": "offline-subtitle-key",
          "username": "offline",
          "password": "offline-subtitle-password",
        },
      },
    )
    restored = await DeploymentConfigService.get(VIDEO_RESOLVER_CONFIG_KEY)
    assert (
      isinstance(restored, VideoResolverConfig) and restored.subtitle_lookup is not None
    )
    assert restored.subtitle_lookup.api_key.get_secret_value() == "offline-subtitle-key"
    assert await MediaInterpretationBehaviorResolver.can_handle_automatic()

    subtitled_id = await _store_video(embedded)
    spoken_id = await _store_video(spoken, filename="Telemetry.mp4")
    linked_id = await _store_video(silent)
    parent = seed_block(
      BlockForm(resolver="core.text.v1", content='{"title":"Recovery drill"}')
    )
    srt = await _store_file(
      b"1\n00:00:01,000 --> 00:00:02,000\nExplicit linked cue\n",
      filename="Explicit.srt",
    )
    assert parent.id is not None and srt.id is not None
    seed_relation(parent.id, linked_id, "attachment")
    seed_relation(linked_id, srt.id, "subtitle")
    sibling = await _store_file(
      b"1\n00:00:01,000 --> 00:00:02,000\nUnlinked sibling cue\n",
      filename="Recovery drill.srt",
    )
    assert sibling.id is not None
    seed_relation(parent.id, sibling.id, "Recovery drill.srt")
    seed_relation(linked_id, sibling.id, "attachment")

    # Prefix matching must preserve the colon delimiter and escape LIKE wildcards.
    for content in ("caption_%/", "caption_%/:v1", "caption_%/suffix", "caption_AX/:v1"):
      seed_relation(linked_id, sibling.id, content)
    async with graph_uow() as uow:
      exact = await uow.relations.get_outgoing_blocks((linked_id,), "caption_%/")
      prefixed = await uow.relations.get_outgoing_blocks(
        (linked_id,), "caption_%/", include_prefixed=True
      )
    assert {edge.content for edge, _ in exact} == {"caption_%/"}
    assert {edge.content for edge, _ in prefixed} == {"caption_%/", "caption_%/:v1"}

    for video_id in (subtitled_id, spoken_id, linked_id):
      await _execute_job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": video_id})
    assert [block for block, _ in chat_calls] == [subtitled_id, spoken_id, linked_id]
    assert asr_calls == ["offline-video"]
    assert lookup_calls == [spoken]
    assert _SUBTITLE in (await _children(subtitled_id, "subtitle"))[0].content
    assert _TRANSCRIPT in (await _children(spoken_id, "transcript"))[0].content
    (linked,) = await _children(linked_id, "subtitle")
    assert linked.content == "[00:01] Explicit linked cue"
    linked_channel = video_contexts[linked_id]["faithful_text_channels"][0]
    assert linked_channel["source"] == "linked_subtitle"
    assert linked_channel["provenance"] == {
      "source_block_id": srt.id,
      "source_updated_at": srt.updated_at.isoformat(),
    }
    assert video_contexts[linked_id]["focal_block"]["facts"]["title_hint"] is None
    spoken_context = video_contexts[spoken_id]
    assert spoken_context["focal_block"]["facts"]["title_hint"] == "Telemetry.mp4"
    external, transcript, _ = spoken_context["faithful_text_channels"]
    assert external["source"] == "external_lookup"
    assert external["provenance"]["match_method"] == "title_query"
    assert external["provenance"]["query"] == "Telemetry.mp4"
    assert transcript["source"] == "asr" and transcript["complete"]
    (old,) = await _children(subtitled_id, "interpretation")
    assert old.resolver == "core.markdown.v1" and old.id is not None
    (entity,) = await _children(old.id, "discusses")
    assert entity.resolver == "core.markdown.v1" and entity.content == "# Orbital checkout"
    assert not read_relations(old.id, content="edited")
    (old_ocr,) = await _children(subtitled_id, "text")
    await _execute_job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": subtitled_id})
    assert len(chat_calls) == 3

    fallback = [await _store_video(silent) for _ in range(3)]
    marked = await _store_video(silent)
    await MediaInterpretationBehaviorResolver.record_candidate(marked)
    job = await _execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    assert job.state["selected"] == job.state["interpreted"] == 4
    assert [block for block, _ in chat_calls[3:]] == [marked, *fallback]
    assert "Matched public caption" in (await _children(marked, "subtitle"))[0].content
    repeat = await _execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    assert repeat.state["selected"] == 0 and len(chat_calls) == 7

    ocr_text = "Revised payload label"
    await _execute_job(
      EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": subtitled_id, "recompute": True}
    )
    first, revised = await _children(subtitled_id, "interpretation")
    new_ocr = (await _children(subtitled_id, "text"))[-1]
    assert (
      first.id == old.id and revised.id != old.id and revised.resolver == "core.markdown.v1"
    )
    assert [
      edge.to_block_id
      for edge in read_relations(old.id, include_in=False, content="edited")
    ] == [revised.id]
    assert new_ocr.id != old_ocr.id and ocr_text in new_ocr.content
    assert len(await _children(subtitled_id, "subtitle")) == 1
    assert len(await _children(subtitled_id, "text")) == 2

    maintenance = await LexicalRetrievalManager.maintain(materialize_missing=False)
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

    long_video = await _store_video(silent)
    long_text = (_OPENING + " and sensor inspection. " + "sensor logs " * 8 + "\n") * 230
    assert len(long_text) > 24_000
    subtitle = seed_block(BlockForm(resolver="core.text.v1", content=long_text + _TAIL))
    assert subtitle.id is not None
    seed_relation(long_video, subtitle.id, "subtitle")
    await _execute_job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": long_video})
    assert (
      len(read_pages) >= 3
      and read_pages[0]["truncated"] is True
      and read_pages[-1]["has_more"] is False
    )
    (long_interpretation,) = await _children(long_video, "interpretation")
    assert _OPENING in long_interpretation.content and _TAIL in long_interpretation.content

    await DeploymentConfigService.replace(
      VIDEO_RESOLVER_CONFIG_KEY, VIDEO_RESOLVER_CONFIG_SCHEMA, {}
    )
    with TestSession() as db:
      model = db.get(AIModelModel, model_id)
      assert model is not None
      model.capabilities = (
        ChatCapability(
          input_modalities=("text",),
          output_modalities=("text",),
          features=("tool_calling",),
        ),
      )
      db.commit()
    empty = await _store_video(silent)
    before = len(chat_calls)
    await _execute_job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": empty})
    result = await _execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    assert result.state["unavailable"] == 1
    (diagnostic,) = cast(list[dict[str, Any]], result.state["diagnostics"])
    assert diagnostic["reason"] == "media_input_unavailable"
    assert len(chat_calls) == before and not await _children(empty, "interpretation")

  async_runner.run(journey())
