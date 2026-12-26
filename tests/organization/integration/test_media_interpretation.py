"""Real-storage vertical proof for media textualization and interpretation Jobs."""

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.database import read_relations


import asyncio
import json
import logging
from pathlib import Path
import typing
from unittest.mock import patch

import aiohttp
from multidict import CIMultiDict, CIMultiDictProxy
import pytest
import sqlalchemy
from yarl import URL

import inkcre_core.business.organization_job  # noqa: F401  # exact Job registration
from inkcre_core.business.ai import AIManager
from inkcre_core.business.cron import CronManager
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.resolver.audio import (
  AUDIO_RESOLVER_CONFIG_KEY,
  AUDIO_RESOLVER_CONFIG_SCHEMA,
)
from inkcre_core.business.info_base.resolver.image import (
  IMAGE_RESOLVER_CONFIG_KEY,
  IMAGE_RESOLVER_CONFIG_SCHEMA,
)
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_SCHEMA,
)
from inkcre_core.business.info_base.storage import (
  PostgreSQLBinaryStorage,
  StorageManager,
  WritableStorage,
)
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import (
  SUBMIT_GRAPH_TOOL,
  MediaInterpretationBehaviorResolver,
  _shared,
  media_interpretation,
)
from inkcre_core.business.organization_media import (
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  MEDIA_INTERPRETATION_JOB_TYPE,
)
from tests.database import TestSession, seed_blocks
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  AssistantMessage,
  ChatCapability,
  ImageContentPart,
  TextContentPart,
  ToolCall,
  ToolResultMessage,
  UserMessage,
  OCRCapability,
  OCRResult,
  TranscriptionCapability,
  TranscriptionResult,
)
from inkcre_core.schemas.cron import CronModel
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from inkcre_core.schemas.organization import MediaInterpretationConfig


pytestmark = pytest.mark.database

ASSETS = Path(__file__).parents[2] / "assets" / "semantic-content"
CONFIG_KEYS = (
  IMAGE_RESOLVER_CONFIG_KEY,
  AUDIO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_KEY,
)


def _reset_runtime_rows() -> None:
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text(
        "TRUNCATE TABLE inkcre.block_lexical_records, inkcre.jobs, inkcre.crons, "
        "inkcre.relations, inkcre.blocks, inkcre.storage_blobs CASCADE"
      )
    )
    db.commit()


def _backup_configs() -> dict[str, dict[str, typing.Any]]:
  with TestSession() as db:
    return {
      key: record.model_dump()
      for key in CONFIG_KEYS
      if (record := db.get(DeploymentConfigModel, key)) is not None
    }


def _restore_configs(backup: dict[str, dict[str, typing.Any]]) -> None:
  with TestSession() as db:
    for key in CONFIG_KEYS:
      current = db.get(DeploymentConfigModel, key)
      if current is not None:
        db.delete(current)
    db.flush()
    for record in backup.values():
      db.add(DeploymentConfigModel.model_validate(record))
    db.commit()


async def _stored_media(resolver: str, content: bytes) -> BlockModel:
  async with graph_uow() as uow:
    storage = StorageManager.from_record(await uow.storage.get(-4))
    assert isinstance(storage, WritableStorage)
    pointer = await storage.create_content(content, uow.storage)
    return await uow.blocks.create(
      BlockForm(storage=-4, resolver=resolver, content=pointer)
    )


def _related(block: int, role: str) -> tuple[BlockModel, ...]:
  relations = read_relations(
    block,
    include_in=False,
    include_out=True,
    content=role,
  )
  with TestSession() as db:
    return tuple(
      target
      for relation in relations
      if (target := db.get(BlockModel, relation.to_block_id)) is not None
    )


def test_scanning_and_clearing_absent_markers_leave_no_descriptor(
  async_runner, monkeypatch: pytest.MonkeyPatch
) -> None:
  behavior = "test.organization.unrecorded.v1"
  monkeypatch.setitem(
    ResolverManager.RESOLVER_CLS, behavior, MediaInterpretationBehaviorResolver
  )
  monkeypatch.setattr(media_interpretation, "MEDIA_INTERPRETATION_BEHAVIOR", behavior)

  async def scenario() -> None:
    assert await _shared.candidate_seed_ids(behavior, 1) == ()
    await media_interpretation._candidates(None)
    async with graph_uow() as uow:
      await media_interpretation._clear_deferred(-1, uow)
      assert await uow.blocks.find_content(behavior, "") is None

  async_runner.run(scenario())


def test_pdf_index_and_refresh_use_one_document_for_text_and_metadata(
  async_runner, semantic_content_assets: Path
) -> None:
  async_runner.run(StorageManager.setup_builtin_storages_async())
  content = (semantic_content_assets / "document.pdf").read_bytes()
  block = async_runner.run(_stored_media("core.pdf.v1", content))
  record = async_runner.run(LexicalRetrievalManager._project(block))
  assert "InKCre semantic content" in record.label
  assert record.text and "authoritative write-ahead log" in record.text

  resolver = ResolverManager.get(block)
  assert async_runner.run(resolver.get_label()) == record.label
  # A storage pointer can return a different document between reads.
  updated = content.replace(b"semantic", b"modified").replace(
    b"write-ahead", b"transaction"
  )
  with patch.object(
    PostgreSQLBinaryStorage, "get_raw_content", side_effect=[updated, content]
  ):
    text = async_runner.run(resolver.get_text(context="lexical", refresh=True))
    assert text and "authoritative transaction log" in text
    assert "title: InKCre modified content" in text
    assert "InKCre modified content" in async_runner.run(resolver.get_label())


def test_media_textualization_interpretation_and_lexical_recall(
  async_runner,
  job_execution,
  monkeypatch: pytest.MonkeyPatch,
  semantic_content_assets: Path,
) -> None:
  assert semantic_content_assets == ASSETS
  _reset_runtime_rows()
  register_core_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  backup = _backup_configs()
  provider_id: int | None = None
  model_id: int | None = None
  agent_id: int | None = None
  faithful_calls: list[tuple[int, str]] = []
  agent_modalities: list[str] = []

  try:
    with TestSession() as db:
      provider = AIProviderModel(
        name="Media acceptance provider",
        dialect="core.alibaba-model-studio.v1",
        config={"api_key": "unused"},
      )
      db.add(provider)
      db.flush()
      provider_id = provider.id
      assert provider_id is not None

      model = AIModelModel(
        provider=provider_id,
        native_model_id="media-acceptance-model",
        capabilities=(
          ChatCapability(
            input_modalities=["text", "image", "audio"],
            output_modalities=["text"],
            features=["tool_calling"],
          ),
          OCRCapability(input_modalities=("image",), output_modalities=("text",)),
          TranscriptionCapability(input_modalities=("audio",), output_modalities=("text",)),
        ),
      )
      db.add(model)
      db.flush()
      model_id = model.id
      assert model_id is not None

      agent = AgentDefinitionModel(
        name="Media interpretation acceptance Agent",
        system_prompt="Submit one concise interpretation connected to the focal Block.",
        tools=(SUBMIT_GRAPH_TOOL,),
        tool_choice="auto",
        model=model_id,
        max_model_calls_per_turn=2,
      )
      db.add(agent)
      db.commit()
      db.refresh(agent)
      agent_id = agent.id
      assert agent_id is not None

    async_runner.run(
      DeploymentConfigService.replace(
        IMAGE_RESOLVER_CONFIG_KEY,
        IMAGE_RESOLVER_CONFIG_SCHEMA,
        {"text_model": model_id},
      )
    )
    async_runner.run(
      DeploymentConfigService.replace(
        AUDIO_RESOLVER_CONFIG_KEY,
        AUDIO_RESOLVER_CONFIG_SCHEMA,
        {"transcript_model": model_id},
      )
    )
    async_runner.run(
      DeploymentConfigService.replace(
        VIDEO_RESOLVER_CONFIG_KEY,
        VIDEO_RESOLVER_CONFIG_SCHEMA,
        {"text_model": model_id, "transcript_model": model_id},
      )
    )
    async_runner.run(
      DeploymentConfigService.replace(
        MEDIA_INTERPRETATION_CONFIG_KEY,
        MEDIA_INTERPRETATION_CONFIG_SCHEMA,
        {
          "image_agent": agent_id,
          "audio_agent": 2**62,
          "video_agent": agent_id,
        },
      )
    )

    image = async_runner.run(
      _stored_media("core.image.v1", (ASSETS / "image.png").read_bytes())
    )
    audio = async_runner.run(
      _stored_media("core.audio.v1", (ASSETS / "audio.wav").read_bytes())
    )
    video = async_runner.run(
      _stored_media(
        "core.video.v1",
        (ASSETS / "video-subtitled.mkv").read_bytes(),
      )
    )
    pdf = async_runner.run(
      _stored_media("core.pdf.v1", (ASSETS / "document.pdf").read_bytes())
    )
    assert image.id is not None and audio.id is not None and video.id is not None

    async def chat(_cls, model, messages, tools=(), tool_choice=None):
      assert model == model_id
      assert tools
      assert tool_choice == "auto"
      if isinstance(messages[-1], UserMessage):
        text_part = messages[-1].content[0]
        assert isinstance(text_part, TextContentPart)
        context = json.loads(text_part.text)
        focal = context["focal_block"]
        if focal["resolver"] == "core.video.v1":
          channels = context["faithful_text_channels"]
          assert any(channel["role"] == "subtitle" for channel in channels)
          assert all(channel["block_id"] > 0 for channel in channels)
          assert all(
            isinstance(part, ImageContentPart) for part in messages[-1].content[1:]
          )
          modality = "video"
        else:
          modality = messages[-1].content[1].type
        agent_modalities.append(modality)
        return AssistantMessage(
          tool_calls=(
            ToolCall(
              id=f"interpret-{focal['id']}",
              tool=SUBMIT_GRAPH_TOOL,
              arguments={
                "graph": {
                  "blocks": [
                    {
                      "id": -1,
                      "resolver": "core.text.v1",
                      "content": (
                        f"orbital integration strategy interpreted from {modality}"
                      ),
                    }
                  ],
                  "relations": [
                    {
                      "from_block_id": focal["id"],
                      "to_block_id": -1,
                      "content": "interpretation",
                    }
                  ],
                }
              },
            ),
          )
        )
      assert isinstance(messages[-1], ToolResultMessage)
      assert not messages[-1].results[0].is_error
      return AssistantMessage(content="complete")

    async def ocr(_cls, model, image):
      assert model == model_id
      if image.mime_type == "image/jpeg":
        faithful_calls.append((model, "video keyframe OCR"))
        return OCRResult(text="integration status display")
      faithful_calls.append((model, "image OCR"))
      return OCRResult(text="optical flight software checklist")

    async def transcribe(_cls, model, audio):
      assert model == model_id and audio.mime_type == "audio/wav"
      faithful_calls.append((model, "audio transcription"))
      return TranscriptionResult(text="spoken verification gate")

    monkeypatch.setattr(AIManager, "chat", classmethod(chat))
    monkeypatch.setattr(AIManager, "ocr", classmethod(ocr))
    monkeypatch.setattr(AIManager, "transcribe", classmethod(transcribe))

    # Automatic indexing must not use a model, nor consume explicit permission.
    shallow = async_runner.run(LexicalRetrievalManager.maintain(materialize_missing=False))
    assert shallow.indexed == 4
    assert not faithful_calls
    assert not async_runner.run(LexicalRetrievalManager.has_missing_or_stale_projection())

    limited = async_runner.run(
      LexicalRetrievalManager.maintain(LexicalMaintenanceOptions(max_records=1))
    )
    assert limited.next_after_block == image.id
    assert len(faithful_calls) == 1 and len(_related(image.id, "text")) == 1
    assert not _related(audio.id, "transcript")
    first_maintenance = async_runner.run(
      LexicalRetrievalManager.maintain(
        LexicalMaintenanceOptions(max_records=30, scan_page_size=3)
      )
    )
    assert first_maintenance.failed == first_maintenance.unavailable == 0
    expected_roles: dict[int, tuple[str, ...]] = {
      image.id: ("text",),
      audio.id: ("transcript",),
      video.id: ("subtitle", "text"),
    }
    for parent, roles in expected_roles.items():
      for role in roles:
        assert len(_related(parent, role)) == 1

    clues = {
      image.id: "optical flight software checklist",
      audio.id: "spoken verification gate",
      video.id: "Flight software integration rehearsal",
    }
    for parent, clue in clues.items():
      result = async_runner.run(LexicalRetrievalManager.retrieve_local(clue))
      assert result.matches
      assert result.matches[0].block.id in {
        child.id for role in expected_roles[parent] for child in _related(parent, role)
      }
    pdf_body = async_runner.run(
      LexicalRetrievalManager.retrieve_local("authoritative write-ahead log")
    )
    assert pdf_body.matches[0].block.id == pdf.id

    assert not _related(video.id, "transcript")

    faithful_call_count = len(faithful_calls)
    reads = 0
    read = PostgreSQLBinaryStorage.read_content

    async def count_read(*args, **kwargs):
      nonlocal reads
      reads += 1
      return await read(*args, **kwargs)

    monkeypatch.setattr(PostgreSQLBinaryStorage, "read_content", count_read)
    rebuild = async_runner.run(
      LexicalRetrievalManager.rebuild(
        LexicalMaintenanceOptions(max_records=30, scan_page_size=3)
      )
    )
    assert rebuild.failed == rebuild.unavailable == 0
    assert len(faithful_calls) == faithful_call_count
    assert reads == 4  # One metadata read per file. All children are already present.
    for parent, roles in expected_roles.items():
      for role in roles:
        assert len(_related(parent, role)) == 1

    async_runner.run(JobManager.sync_job_types())
    with TestSession() as db:
      cron = CronModel(
        schedule="* * * * *",
        job_type=MEDIA_INTERPRETATION_JOB_TYPE,
        job_parameters={},
      )
      db.add(cron)
      db.commit()
      db.refresh(cron)
      assert cron.id is not None
      cron_id = cron.id

    job = async_runner.run(CronManager.run_now(cron_id))
    assert job.id is not None
    assert async_runner.run(JobManager.run(job.id))
    with TestSession() as db:
      persisted = db.get(JobModel, job.id)
      assert persisted is not None
      assert persisted.status == JobStatus.FINISHED
      assert persisted.state == {
        "selected": 3,
        "interpreted": 2,
        "unavailable": 1,
        "failed": 0,
        "no_output": 0,
        "diagnostics": [
          {
            "block": audio.id,
            "modality": "audio",
            "outcome": "unavailable",
            "reason": "agent_not_locally_executable",
          }
        ],
      }
    assert agent_modalities == ["image", "video"]
    assert len(_related(image.id, "interpretation")) == 1
    assert not _related(audio.id, "interpretation")
    assert len(_related(video.id, "interpretation")) == 1

    interpretation_maintenance = async_runner.run(LexicalRetrievalManager.maintain())
    assert interpretation_maintenance.failed == 0
    interpretation = async_runner.run(
      LexicalRetrievalManager.retrieve_local("orbital integration strategy")
    )
    assert len(interpretation.matches) == 2
    assert {match.block.id for match in interpretation.matches} == {
      _related(image.id, "interpretation")[0].id,
      _related(video.id, "interpretation")[0].id,
    }

    second = async_runner.run(JobManager.create(MEDIA_INTERPRETATION_JOB_TYPE, {}))
    assert second.id is not None
    assert async_runner.run(JobManager.run(second.id))
    with TestSession() as db:
      persisted = db.get(JobModel, second.id)
      assert persisted is not None
      assert persisted.state["selected"] == 1
      assert persisted.state["unavailable"] == 1
  finally:
    _restore_configs(backup)
    with TestSession() as db:
      if agent_id is not None:
        stored_agent = db.get(AgentDefinitionModel, agent_id)
        if stored_agent is not None:
          db.delete(stored_agent)
      if model_id is not None:
        stored_model = db.get(AIModelModel, model_id)
        if stored_model is not None:
          db.delete(stored_model)
      if provider_id is not None:
        stored_provider = db.get(AIProviderModel, provider_id)
        if stored_provider is not None:
          db.delete(stored_provider)
      db.commit()
    _reset_runtime_rows()


def test_media_job_scan_advances_past_failed_first_batch(
  async_runner, job_execution, monkeypatch, caplog
):
  _reset_runtime_rows()
  register_core_resolvers()
  url = URL("https://media.invalid/image?signature=secret-value")
  request = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
  with TestSession() as db, db.begin():
    *images, video = seed_blocks(
      [
        *(BlockForm(resolver="core.image.v1", content=f"image {i}") for i in range(20)),
        BlockForm(resolver="core.video.v1", content="video"),
      ],
      db,
    )
    (interpretation,) = seed_blocks(
      [BlockForm(resolver="core.text.v1", content="interpretation")], db
    )
  assert video.id is not None and interpretation.id is not None
  async_runner.run(MediaInterpretationBehaviorResolver.record_candidate(video.id))

  async def config(key):
    assert key == MEDIA_INTERPRETATION_CONFIG_KEY
    return MediaInterpretationConfig(image_agent=5, audio_agent=6, video_agent=7)

  async def can_execute(agent, modality):
    return (agent, modality) in {(5, "image"), (7, "video")}

  async def run_agent(block, agent):
    if block.id == video.id:
      assert agent == 7
      async with graph_uow() as uow:
        await uow.relations.create_many(
          [
            RelationCreateForm(
              from_block_id=video.id,
              to_block_id=interpretation.id,
              content="interpretation",
            )
          ]
        )
      return "completed"
    if block.id == images[2].id:
      raise ValueError("corrupt image")
    raise aiohttp.ClientResponseError(
      request, (), status=403 if block.id == images[1].id else 404
    )

  monkeypatch.setattr(DeploymentConfigService, "get", config)
  monkeypatch.setattr(media_interpretation, "_can_execute", can_execute)
  monkeypatch.setattr(media_interpretation, "_run_agent", run_agent)
  # Capture this module's records independently of process-wide logging configuration.
  logger = logging.Logger(media_interpretation.__name__)
  logger.addHandler(caplog.handler)
  monkeypatch.setattr(media_interpretation, "logger", logger)

  async def job_state(after_block):
    job = await JobManager.create(
      MEDIA_INTERPRETATION_JOB_TYPE, {"after_block": after_block}
    )
    assert job.id is not None and await JobManager.run(job.id)
    with TestSession() as db:
      persisted = db.get(JobModel, job.id)
      assert persisted is not None and persisted.status == JobStatus.FINISHED
      return persisted.state

  try:
    default = async_runner.run(media_interpretation._candidates(None))
    assert [block.id for block in default] == [video.id, *(b.id for b in images[:-1])]

    async_runner.run(JobManager.sync_job_types())
    first = async_runner.run(job_state(0))
    assert first["selected"] == first["failed"] == 20
    assert first["next_after_block"] == images[-1].id
    assert [d["block"] for d in first["diagnostics"]] == [b.id for b in images]
    assert [d["reason"] for d in first["diagnostics"][:3]] == [
      "http_404",
      "http_403",
      "ValueError",
    ]
    assert "http_403" in caplog.text and "http_404" in caplog.text
    assert "ValueError: corrupt image" in caplog.text
    assert "secret-value" not in json.dumps(first) + caplog.text
    assert "media.invalid" not in json.dumps(first) + caplog.text

    second = async_runner.run(job_state(first["next_after_block"]))
    assert second["selected"] == second["interpreted"] == 1
    assert second["failed"] == 0 and "next_after_block" not in second
    assert [block.id for block in _related(video.id, "interpretation")] == [
      interpretation.id
    ]
  finally:
    _reset_runtime_rows()


def test_automatic_media_job_defers_permanent_and_abstained_items(
  async_runner, job_execution, monkeypatch
):
  _reset_runtime_rows()
  register_core_resolvers()
  url = URL("https://media.invalid/item")
  request = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
  with TestSession() as db, db.begin():
    dead_404, transient_503, abstained_video, ok_image = seed_blocks(
      [
        BlockForm(resolver="core.image.v1", content="dead"),
        BlockForm(resolver="core.image.v1", content="transient"),
        BlockForm(resolver="core.video.v1", content="abstained"),
        BlockForm(resolver="core.image.v1", content="ok"),
      ],
      db,
    )
    (interp_ok, interp_retried) = seed_blocks(
      [
        BlockForm(resolver="core.text.v1", content="ok interpretation"),
        BlockForm(resolver="core.text.v1", content="retried interpretation"),
      ],
      db,
    )
  assert (
    dead_404.id is not None
    and transient_503.id is not None
    and abstained_video.id is not None
    and ok_image.id is not None
    and interp_ok.id is not None
    and interp_retried.id is not None
  )

  async def config(key):
    assert key == MEDIA_INTERPRETATION_CONFIG_KEY
    return MediaInterpretationConfig(image_agent=5, audio_agent=6, video_agent=7)

  async def can_execute(agent, modality):
    return (agent, modality) in {(5, "image"), (7, "video")}

  succeed_abstained = False
  attempts: list[int] = []

  async def run_agent(block, agent, *, recompute=False, previous=None):
    del agent, recompute, previous
    assert block.id is not None
    attempts.append(block.id)
    if block.id == dead_404.id:
      raise aiohttp.ClientResponseError(request, (), status=404)
    if block.id == transient_503.id:
      raise aiohttp.ClientResponseError(request, (), status=503)
    if block.id == abstained_video.id:
      if not succeed_abstained:
        return "abstained"
      async with graph_uow() as uow:
        await uow.relations.create_many(
          [
            RelationCreateForm(
              from_block_id=abstained_video.id,
              to_block_id=interp_retried.id,
              content="interpretation",
            )
          ]
        )
      return "completed"
    async with graph_uow() as uow:
      await uow.relations.create_many(
        [
          RelationCreateForm(
            from_block_id=ok_image.id, to_block_id=interp_ok.id, content="interpretation"
          )
        ]
      )
    return "completed"

  monkeypatch.setattr(DeploymentConfigService, "get", config)
  monkeypatch.setattr(media_interpretation, "_can_execute", can_execute)
  monkeypatch.setattr(media_interpretation, "_run_agent", run_agent)

  async def run_job(parameters: dict) -> dict:
    job = await JobManager.create(MEDIA_INTERPRETATION_JOB_TYPE, parameters)
    assert job.id is not None and await JobManager.run(job.id)
    with TestSession() as db:
      persisted = db.get(JobModel, job.id)
      assert persisted is not None and persisted.status == JobStatus.FINISHED
      return persisted.state

  try:
    async_runner.run(JobManager.sync_job_types())
    first = async_runner.run(run_job({}))
    assert first["selected"] == 4
    assert first["interpreted"] == 1
    assert first["failed"] == 2
    assert first["no_output"] == 1

    # Internal deferral edges are hidden from Agent relation context.
    neighborhood = async_runner.run(
      media_interpretation.Neighborhood.load(abstained_video, "media")
    )
    ctx = async_runner.run(neighborhood.describe())
    assert not any(
      str(item["property"]).startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
      for item in ctx
    )

    # Second default run skips 404 and abstained, retrying only transient 503.
    attempts.clear()
    second = async_runner.run(run_job({}))
    assert second["selected"] == 1 and second["failed"] == 1
    assert attempts == [transient_503.id]

    # Re-marking candidate clears deferral and re-selects abstained_video.
    async_runner.run(
      MediaInterpretationBehaviorResolver.record_candidate(abstained_video.id)
    )
    candidate_ids = [b.id for b in async_runner.run(media_interpretation._candidates(None))]
    assert abstained_video.id in candidate_ids and dead_404.id not in candidate_ids

    # Updating dead_404's block timestamp invalidates its deferral automatically.
    with TestSession() as db, db.begin():
      db.connection().execute(
        sqlalchemy.text(
          "UPDATE inkcre.blocks SET updated_at = updated_at + INTERVAL '5 seconds' "
          "WHERE id = :id"
        ),
        {"id": dead_404.id},
      )
    refreshed_ids = [b.id for b in async_runner.run(media_interpretation._candidates(None))]
    assert dead_404.id in refreshed_ids

    # Explicit retry_deferred includes deferred items; succeeding clears deferral.
    succeed_abstained = True
    attempts.clear()
    retried = async_runner.run(run_job({"retry_deferred": True}))
    assert abstained_video.id in attempts
    assert retried["interpreted"] == 1
    assert _related(abstained_video.id, "interpretation")
    assert not any(
      edge.content.startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
      for edge in read_relations(abstained_video.id, include_in=False)
    )
  finally:
    _reset_runtime_rows()


@pytest.fixture
def image_for_extraction(async_runner, semantic_content_assets):
  _reset_runtime_rows()
  register_core_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  backup = _backup_configs()

  try:
    async_runner.run(
      DeploymentConfigService.replace(
        IMAGE_RESOLVER_CONFIG_KEY, IMAGE_RESOLVER_CONFIG_SCHEMA, {"text_model": 1}
      )
    )
    yield async_runner.run(
      _stored_media("core.image.v1", (semantic_content_assets / "image.png").read_bytes())
    )
  finally:
    _restore_configs(backup)
    _reset_runtime_rows()


def test_extraction_without_models_reads_only_video_for_embedded_subtitles(
  async_runner, image_for_extraction, semantic_content_assets, monkeypatch, sql_reads
):
  async def unconfigured(key):
    return None

  monkeypatch.setattr(DeploymentConfigService, "get", unconfigured)

  async def scenario():
    await _stored_media(
      "core.audio.v1", (semantic_content_assets / "audio.wav").read_bytes()
    )
    video = await _stored_media(
      "core.video.v1", (semantic_content_assets / "video-subtitled.mkv").read_bytes()
    )
    report = await LexicalRetrievalManager.maintain(materialize_missing=False)
    assert report.indexed == 3
    sql_reads.clear()
    await LexicalRetrievalManager.maintain()
    assert sum("storage_blobs" in sql for sql in sql_reads) == 1
    assert video.id and len(_related(video.id, "subtitle")) == 1

  async_runner.run(scenario())


def test_slow_extraction_does_not_hold_back_other_pages_or_repeat_empty_results(
  async_runner, monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def exercise():
    async with graph_uow() as uow:
      text = await uow.blocks.create(
        BlockForm(resolver="core.text.v1", content="already readable")
      )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_ocr(_cls, *args, **kwargs):
      nonlocal calls
      calls += 1
      started.set()
      await release.wait()
      return OCRResult(text=" ")

    monkeypatch.setattr(AIManager, "ocr", classmethod(slow_ocr))
    maintenance = asyncio.create_task(
      LexicalRetrievalManager.maintain(LexicalMaintenanceOptions(scan_page_size=1))
    )
    try:
      async with asyncio.timeout(5):
        await started.wait()
        found = await LexicalRetrievalManager.retrieve_local("already readable")
        assert [m.block.id for m in found.matches] == [text.id]
        metadata = await LexicalRetrievalManager.retrieve_local("image")
        assert [m.block.id for m in metadata.matches] == [image.id]
        await LexicalRetrievalManager.maintain()
    finally:
      release.set()
      await maintenance
    await LexicalRetrievalManager.maintain()
    assert calls == 1
    await LexicalRetrievalManager.rebuild()
    assert calls == 2

  async_runner.run(exercise())


@pytest.mark.parametrize("missing", ["storage", "resolver"])
def test_peer_without_source_handler_leaves_extraction_for_another_peer(
  async_runner, monkeypatch, image_for_extraction, missing
):
  image = image_for_extraction
  async_runner.run(LexicalRetrievalManager.maintain(materialize_missing=False))
  reads = calls = 0
  read = PostgreSQLBinaryStorage.read_content

  async def count_read(*args, **kwargs):
    nonlocal reads
    reads += 1
    return await read(*args, **kwargs)

  async def extract(_cls, *args, **kwargs):
    nonlocal calls
    calls += 1
    return OCRResult(text="another peer transcribed this")

  monkeypatch.setattr(PostgreSQLBinaryStorage, "read_content", count_read)
  monkeypatch.setattr(AIManager, "ocr", classmethod(extract))
  with monkeypatch.context() as peer:
    if missing == "storage":
      peer.delitem(StorageManager._STORAGE_CLASSES, "postgresql_binary")
      reason = "storage_unavailable"
    else:
      peer.delitem(ResolverManager.RESOLVER_CLS, "core.image.v1")
      reason = "unsupported_lexical_text"
    unavailable = async_runner.run(LexicalRetrievalManager.maintain())
    assert unavailable.unavailable == 1 and unavailable.failed == 0
    assert unavailable.diagnostics[0].reason == reason
    assert (reads, calls) == (0, 0)
  async_runner.run(LexicalRetrievalManager.maintain())
  async_runner.run(LexicalRetrievalManager.maintain())
  assert (reads, calls) == (1, 1)
  assert len(_related(image.id, "text")) == 1
  assert async_runner.run(LexicalRetrievalManager.retrieve_local("transcribed")).matches


def test_legacy_writer_invalidates_shallow_projection(
  async_runner, monkeypatch, image_for_extraction
):
  image = image_for_extraction
  async_runner.run(LexicalRetrievalManager.maintain(materialize_missing=False))
  # A pre-marker Peer replaces the projection without knowing about shallow_projection_at.
  with TestSession() as db, db.begin():
    db.connection().execute(
      sqlalchemy.text(
        "UPDATE inkcre.block_lexical_records SET label='legacy image', "
        "updated_at=CURRENT_TIMESTAMP WHERE block=:block"
      ),
      {"block": image.id},
    )

  async def unexpected(_cls, *args, **kwargs):
    pytest.fail("An older writer's completed projection cannot be used to start extraction")

  monkeypatch.setattr(AIManager, "ocr", classmethod(unexpected))
  async_runner.run(LexicalRetrievalManager.maintain())
  assert async_runner.run(LexicalRetrievalManager.retrieve_local("legacy image")).matches


def test_extraction_cannot_attach_stale_text_after_an_edit(
  async_runner, monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def edit_during_call(_cls, *args, **kwargs):
    async with graph_uow() as uow:
      await uow.blocks.edit_block(image.id, "replacement", "core.text.v1", None)
    return OCRResult(text="outdated transcript")

  monkeypatch.setattr(AIManager, "ocr", classmethod(edit_during_call))
  async_runner.run(LexicalRetrievalManager.maintain())
  assert not _related(image.id, "text")
  async_runner.run(LexicalRetrievalManager.maintain())
  assert async_runner.run(LexicalRetrievalManager.retrieve_local("replacement")).matches


def test_child_uses_next_batch_when_parent_exhausts_budget(
  async_runner, monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def extract(_cls, *args, **kwargs):
    return OCRResult(text="bounded extraction")

  monkeypatch.setattr(AIManager, "ocr", classmethod(extract))
  batch = async_runner.run(
    LexicalRetrievalManager.maintain(LexicalMaintenanceOptions(max_records=1))
  )
  assert batch.indexed == 1 and batch.next_after_block == image.id
  assert not async_runner.run(
    LexicalRetrievalManager.retrieve_local("bounded extraction")
  ).matches
  async_runner.run(
    LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(after_block=batch.next_after_block, max_records=1)
    )
  )
  assert async_runner.run(
    LexicalRetrievalManager.retrieve_local("bounded extraction")
  ).matches


def test_late_sweep_cannot_reopen_a_cancelled_attempt(
  async_runner, monkeypatch, image_for_extraction
):
  calls = 0
  project = LexicalRetrievalManager._project

  async def cancelled(_cls, *args, **kwargs):
    nonlocal calls
    calls += 1
    raise asyncio.CancelledError

  async def delay_auto_write(block, *, materialize_missing):
    projection = await project(block, materialize_missing=materialize_missing)
    if not materialize_missing:
      with pytest.raises(asyncio.CancelledError):
        await LexicalRetrievalManager.maintain()
    return projection

  monkeypatch.setattr(AIManager, "ocr", classmethod(cancelled))
  monkeypatch.setattr(LexicalRetrievalManager, "_project", staticmethod(delay_auto_write))
  late = async_runner.run(LexicalRetrievalManager.maintain(materialize_missing=False))
  assert late.indexed == 0 and late.deferred == 1
  async_runner.run(LexicalRetrievalManager.maintain())
  assert calls == 1
  found = async_runner.run(LexicalRetrievalManager.retrieve_local("image"))
  assert [m.block.id for m in found.matches] == [image_for_extraction.id]
