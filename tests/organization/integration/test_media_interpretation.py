"""Real-storage vertical proof for media textualization and interpretation Jobs."""

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
import sqlalchemy
from multidict import CIMultiDict, CIMultiDictProxy
from sqlalchemy.pool import AsyncAdaptedQueuePool
from yarl import URL

import inkcre_core.business.organization_job  # noqa: F401  # exact Job registration
from app.engine import ASYNC_DB_ENGINE
from inkcre_core.business.ai import AIManager
from inkcre_core.business.cron import CronManager
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import ResolverManager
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
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.business.info_base.storage import (
  PostgreSQLBinaryStorage,
  StorageManager,
)
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import (
  MediaInterpretationBehaviorResolver,
  _shared,
  media_interpretation,
)
from inkcre_core.business.organization_media import (
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  MEDIA_INTERPRETATION_JOB_TYPE,
)
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.ai import (
  AssistantMessage,
  ImageContentPart,
  OCRResult,
  TextContentPart,
  ToolResultMessage,
  TranscriptionResult,
  TranscriptionSegment,
  UserMessage,
)
from inkcre_core.schemas.cron import CronForm
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from tests.database import TestSession, read_relations, seed_blocks, seed_relation

from tests.media import store_media
from tests.jobs import execute_job, run_job
from .media import save_interpretation

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("media_graph")]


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


async def test_ocr_skips_sentinels_reuses_text_and_appends_only_changes(
  image_for_extraction, monkeypatch
):
  image = image_for_extraction
  assert image.id is not None
  resolver = ResolverManager.get(image)
  ocr = AsyncMock(
    side_effect=[
      OCRResult(text="NO_VISIBLE_TEXT"),
      OCRResult(text="  Line A\nLine B  "),
      OCRResult(text="Line A\nLine B"),
      OCRResult(text="Updated OCR"),
    ]
  )
  monkeypatch.setattr(AIManager, "ocr", ocr)
  await resolver.get_text(context="lexical")
  assert not _related(image.id, "text")
  await resolver.get_text(context="lexical")
  await resolver.get_text(context="lexical")
  assert ocr.await_count == 2
  model, part = ocr.await_args_list[0].args
  assert (model, part.mime_type) == (1, "image/png")
  await resolver.get_text(context="lexical", refresh=True)
  await resolver.get_text(context="lexical", refresh=True)
  assert sorted(c.content for c in _related(image.id, "text")) == [
    "Line A\nLine B",
    "Updated OCR",
  ]


async def test_transcript_uses_segments_and_preserves_history_on_refresh(
  semantic_content_assets, monkeypatch
):
  await DeploymentConfigService.replace(
    AUDIO_RESOLVER_CONFIG_KEY, AUDIO_RESOLVER_CONFIG_SCHEMA, {"transcript_model": 9}
  )
  audio = await store_media(
    "core.audio.v1", (semantic_content_assets / "audio.wav").read_bytes()
  )
  assert audio.id is not None
  resolver = ResolverManager.get(audio)
  segment = TranscriptionSegment(start_ms=0, end_ms=1000, text="spoken line")
  transcribe = AsyncMock(
    side_effect=[
      TranscriptionResult(text="", segments=(segment,)),
      TranscriptionResult(text="refreshed transcript"),
    ]
  )
  monkeypatch.setattr(AIManager, "transcribe", transcribe)
  await resolver.get_text(context="lexical")
  await resolver.get_text(context="lexical")
  transcribe.assert_awaited_once()
  model, part = transcribe.await_args_list[0].args
  assert (model, part.mime_type) == (9, "audio/wav")
  await resolver.get_text(context="lexical", refresh=True)
  assert sorted(c.content for c in _related(audio.id, "transcript")) == [
    "refreshed transcript",
    "spoken line",
  ]


async def test_first_concurrent_candidates_share_one_descriptor():
  media = MediaInterpretationBehaviorResolver
  with TestSession() as db, db.begin():
    records = seed_blocks(
      (BlockForm(resolver="core.image.v1", content=str(i)) for i in range(3)), db
    )
    ids = [row.id for row in records if row.id is not None]

  assert await _shared.candidate_seed_ids(media.__rsotype__, 3) == ()
  async with graph_uow() as uow:
    assert await uow.blocks.find_content(media.__rsotype__, "") is None

  marked = await asyncio.gather(*(media.record_candidate(key) for key in ids * 2))
  assert len({item.descriptor_block_id for item in marked}) == 1
  assert sum(item.created for item in marked) == len(ids)
  assert len({item.relation_id for item in marked}) == len(ids)
  assert set(await _shared.candidate_seed_ids(media.__rsotype__, 3)) == set(ids)


async def test_pdf_index_and_refresh_use_one_document_for_text_and_metadata(
  semantic_content_assets: Path,
) -> None:
  content = (semantic_content_assets / "document.pdf").read_bytes()
  block = await store_media("core.pdf.v1", content)
  await LexicalRetrievalManager.maintain(materialize_missing=False)
  (hit,) = (
    await LexicalRetrievalManager.retrieve_local("authoritative write-ahead log")
  ).matches
  assert hit.block.id == block.id and "InKCre semantic content" in hit.label

  resolver = ResolverManager.get(block)
  assert await resolver.get_label() == hit.label
  # A storage pointer can return a different document between reads.
  updated = content.replace(b"semantic", b"modified").replace(
    b"write-ahead", b"transaction"
  )
  with patch.object(
    PostgreSQLBinaryStorage, "get_raw_content", side_effect=[updated, content]
  ):
    text = await resolver.get_text(context="lexical", refresh=True)
    assert text and "authoritative transaction log" in text
    assert "title: InKCre modified content" in text
    assert "InKCre modified content" in await resolver.get_label()


async def test_media_textualization_interpretation_and_lexical_recall(
  job_execution,
  media_agent,
  monkeypatch: pytest.MonkeyPatch,
  semantic_content_assets: Path,
) -> None:
  agent_id, model_id = media_agent
  faithful_calls: list[str] = []
  agent_modalities: list[str] = []

  await DeploymentConfigService.replace(
    IMAGE_RESOLVER_CONFIG_KEY,
    IMAGE_RESOLVER_CONFIG_SCHEMA,
    {"text_model": model_id},
  )
  await DeploymentConfigService.replace(
    AUDIO_RESOLVER_CONFIG_KEY,
    AUDIO_RESOLVER_CONFIG_SCHEMA,
    {"transcript_model": model_id},
  )
  await DeploymentConfigService.replace(
    VIDEO_RESOLVER_CONFIG_KEY,
    VIDEO_RESOLVER_CONFIG_SCHEMA,
    {"text_model": model_id, "transcript_model": model_id},
  )
  await DeploymentConfigService.replace(
    MEDIA_INTERPRETATION_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_SCHEMA,
    {
      "image_agent": agent_id,
      "audio_agent": 2**62,
      "video_agent": agent_id,
    },
  )

  image = await store_media(
    "core.image.v1", (semantic_content_assets / "image.png").read_bytes()
  )
  audio = await store_media(
    "core.audio.v1", (semantic_content_assets / "audio.wav").read_bytes()
  )
  video = await store_media(
    "core.video.v1",
    (semantic_content_assets / "video-subtitled.mkv").read_bytes(),
  )
  assert image.id is not None and audio.id is not None and video.id is not None

  async def chat(_cls, model, messages, tools=(), tool_choice=None):
    pool = ASYNC_DB_ENGINE.pool
    assert isinstance(pool, AsyncAdaptedQueuePool) and not pool.checkedout()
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
        assert all(isinstance(part, ImageContentPart) for part in messages[-1].content[1:])
        modality = "video"
      else:
        modality = messages[-1].content[1].type
      agent_modalities.append(modality)
      return save_interpretation(
        focal["id"], f"orbital integration strategy interpreted from {modality}"
      )
    assert isinstance(messages[-1], ToolResultMessage)
    assert not messages[-1].results[0].is_error
    return AssistantMessage(content="complete")

  async def ocr(_cls, model, image):
    assert model == model_id
    if image.mime_type == "image/jpeg":
      faithful_calls.append("video keyframe OCR")
      return OCRResult(text="integration status display")
    faithful_calls.append("image OCR")
    return OCRResult(text="optical flight software checklist")

  async def transcribe(_cls, model, audio):
    assert model == model_id and audio.mime_type == "audio/wav"
    faithful_calls.append("audio transcription")
    return TranscriptionResult(text="spoken verification gate")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
  monkeypatch.setattr(AIManager, "ocr", classmethod(ocr))
  monkeypatch.setattr(AIManager, "transcribe", classmethod(transcribe))

  # Automatic indexing must not use a model, nor consume explicit permission.
  shallow = await LexicalRetrievalManager.maintain(materialize_missing=False)
  assert shallow.indexed == 3
  assert not faithful_calls
  assert not await LexicalRetrievalManager.has_missing_or_stale_projection()

  limited = await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions(max_records=1))
  assert limited.next_after_block == image.id
  assert faithful_calls == ["image OCR"] and len(_related(image.id, "text")) == 1
  assert not _related(audio.id, "transcript")
  first_maintenance = await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(max_records=30, scan_page_size=3)
  )
  assert first_maintenance.failed == first_maintenance.unavailable == 0
  clues = (
    (image.id, "text", "optical flight software checklist"),
    (audio.id, "transcript", "spoken verification gate"),
    (video.id, "subtitle", "Flight software integration rehearsal"),
    (video.id, "text", "integration status display"),
  )
  for parent, role, clue in clues:
    (child,) = _related(parent, role)
    result = await LexicalRetrievalManager.retrieve_local(clue)
    assert result.matches[0].block.id == child.id
  assert not _related(video.id, "transcript")

  faithful_calls.clear()
  rebuild = await LexicalRetrievalManager.rebuild(
    LexicalMaintenanceOptions(max_records=30, scan_page_size=3)
  )
  assert rebuild.failed == rebuild.unavailable == 0
  assert not faithful_calls
  for parent, role, _ in clues:
    assert len(_related(parent, role)) == 1

  await JobManager.sync_job_types()
  cron = await CronManager.create(
    CronForm(schedule="* * * * *", job_type=MEDIA_INTERPRETATION_JOB_TYPE)
  )
  assert cron.id
  persisted = await run_job(await CronManager.run_now(cron.id))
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

  interpretation_maintenance = await LexicalRetrievalManager.maintain()
  assert interpretation_maintenance.failed == 0
  interpretation = await LexicalRetrievalManager.retrieve_local(
    "orbital integration strategy"
  )
  assert len(interpretation.matches) == 2
  assert {match.block.id for match in interpretation.matches} == {
    _related(image.id, "interpretation")[0].id,
    _related(video.id, "interpretation")[0].id,
  }

  second = await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
  assert second.state["selected"] == second.state["unavailable"] == 1


async def test_media_job_scan_advances_past_failed_first_batch(
  job_execution, configured_media, monkeypatch, caplog
):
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
  await MediaInterpretationBehaviorResolver.record_candidate(video.id)

  async def run_agent(block, agent):
    if block.id == video.id:
      seed_relation(video.id, interpretation.id, "interpretation")
      return "completed"
    if block.id == images[2].id:
      raise ValueError("corrupt image")
    raise aiohttp.ClientResponseError(
      request, (), status=403 if block.id == images[1].id else 404
    )

  monkeypatch.setattr(media_interpretation, "_run_agent", run_agent)
  # Capture this module's records independently of process-wide logging configuration.
  logger = logging.Logger(media_interpretation.__name__)
  logger.addHandler(caplog.handler)
  monkeypatch.setattr(media_interpretation, "logger", logger)

  default = await media_interpretation._candidates(None)
  assert [block.id for block in default] == [video.id, *(b.id for b in images[:-1])]

  await JobManager.sync_job_types()
  first = (await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {"after_block": 0})).state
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

  second = (
    await execute_job(
      MEDIA_INTERPRETATION_JOB_TYPE, {"after_block": first["next_after_block"]}
    )
  ).state
  assert second["selected"] == second["interpreted"] == 1
  assert second["failed"] == 0 and "next_after_block" not in second
  assert [block.id for block in _related(video.id, "interpretation")] == [interpretation.id]


async def test_automatic_media_job_defers_permanent_and_abstained_items(
  job_execution, configured_media, monkeypatch
):
  url = URL("https://media.invalid/item")
  request = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
  with TestSession() as db, db.begin():
    dead_404, transient_503, abstained_video, _, interp_ok, interp_retried = seed_blocks(
      [
        BlockForm(resolver="core.image.v1", content="dead"),
        BlockForm(resolver="core.image.v1", content="transient"),
        BlockForm(resolver="core.video.v1", content="abstained"),
        BlockForm(resolver="core.image.v1", content="ok"),
        BlockForm(resolver="core.text.v1", content="ok interpretation"),
        BlockForm(resolver="core.text.v1", content="retried interpretation"),
      ],
      db,
    )
  assert dead_404.id and transient_503.id and abstained_video.id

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
    if block.id == abstained_video.id and not succeed_abstained:
      return "abstained"
    target = interp_retried if block.id == abstained_video.id else interp_ok
    assert target.id is not None
    seed_relation(block.id, target.id, "interpretation")
    return "completed"

  monkeypatch.setattr(media_interpretation, "_run_agent", run_agent)

  await JobManager.sync_job_types()
  first = (await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})).state
  assert first["selected"] == 4
  assert first["interpreted"] == 1
  assert first["failed"] == 2
  assert first["no_output"] == 1

  # Internal deferral edges are hidden from Agent relation context.
  neighborhood = await media_interpretation.Neighborhood.load(abstained_video, "media")
  ctx = await neighborhood.describe()
  assert not any(
    str(item["property"]).startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
    for item in ctx
  )

  # Second default run skips 404 and abstained, retrying only transient 503.
  attempts.clear()
  second = (await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})).state
  assert second["selected"] == 1 and second["failed"] == 1
  assert attempts == [transient_503.id]

  # Re-marking releases the abstained item for one more automatic attempt.
  await MediaInterpretationBehaviorResolver.record_candidate(abstained_video.id)
  attempts.clear()
  await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
  assert attempts == [abstained_video.id, transient_503.id]

  # Editing a dead link releases it without reopening the fresh abstention.
  await BlockService.edit_block(dead_404.id, content="replacement")
  attempts.clear()
  await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
  assert set(attempts) == {dead_404.id, transient_503.id}

  # Explicit retry_deferred includes deferred items; succeeding clears deferral.
  succeed_abstained = True
  attempts.clear()
  retried = (
    await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {"retry_deferred": True})
  ).state
  assert set(attempts) == {dead_404.id, transient_503.id, abstained_video.id}
  assert retried["interpreted"] == 1
  assert _related(abstained_video.id, "interpretation")
  assert not any(
    edge.content.startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
    for edge in read_relations(abstained_video.id, include_in=False)
  )


@pytest.fixture
async def image_for_extraction(semantic_content_assets):
  await DeploymentConfigService.replace(
    IMAGE_RESOLVER_CONFIG_KEY, IMAGE_RESOLVER_CONFIG_SCHEMA, {"text_model": 1}
  )
  return await store_media(
    "core.image.v1", (semantic_content_assets / "image.png").read_bytes()
  )


async def test_extraction_without_models_indexes_embedded_subtitles(
  semantic_content_assets,
):
  await store_media("core.image.v1", (semantic_content_assets / "image.png").read_bytes())
  await store_media("core.audio.v1", (semantic_content_assets / "audio.wav").read_bytes())
  video = await store_media(
    "core.video.v1", (semantic_content_assets / "video-subtitled.mkv").read_bytes()
  )
  report = await LexicalRetrievalManager.maintain(materialize_missing=False)
  assert report.indexed == 3
  await LexicalRetrievalManager.maintain()
  assert video.id
  (subtitle,) = _related(video.id, "subtitle")
  result = await LexicalRetrievalManager.retrieve_local(
    "Flight software integration rehearsal"
  )
  assert result.matches[0].block.id == subtitle.id


async def test_slow_extraction_does_not_hold_back_other_pages_or_repeat_empty_results(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction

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


@pytest.mark.parametrize("missing", ["storage", "resolver"])
async def test_peer_without_source_handler_leaves_extraction_for_another_peer(
  monkeypatch, image_for_extraction, missing
):
  image = image_for_extraction
  await LexicalRetrievalManager.maintain(materialize_missing=False)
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
    unavailable = await LexicalRetrievalManager.maintain()
    assert unavailable.unavailable == 1 and unavailable.failed == 0
    assert unavailable.diagnostics[0].reason == reason
    assert (reads, calls) == (0, 0)
  await LexicalRetrievalManager.maintain()
  await LexicalRetrievalManager.maintain()
  assert (reads, calls) == (1, 1)
  assert len(_related(image.id, "text")) == 1
  assert (await LexicalRetrievalManager.retrieve_local("transcribed")).matches


async def test_legacy_writer_invalidates_shallow_projection(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction
  await LexicalRetrievalManager.maintain(materialize_missing=False)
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
  await LexicalRetrievalManager.maintain()
  assert (await LexicalRetrievalManager.retrieve_local("legacy image")).matches


async def test_extraction_cannot_attach_stale_text_after_an_edit(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def edit_during_call(_cls, *args, **kwargs):
    async with graph_uow() as uow:
      await uow.blocks.edit_block(image.id, "replacement", "core.text.v1", None)
    return OCRResult(text="outdated transcript")

  monkeypatch.setattr(AIManager, "ocr", classmethod(edit_during_call))
  await LexicalRetrievalManager.maintain()
  assert not _related(image.id, "text")
  await LexicalRetrievalManager.maintain()
  assert (await LexicalRetrievalManager.retrieve_local("replacement")).matches


async def test_child_uses_next_batch_when_parent_exhausts_budget(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def extract(_cls, *args, **kwargs):
    return OCRResult(text="bounded extraction")

  monkeypatch.setattr(AIManager, "ocr", classmethod(extract))
  batch = await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions(max_records=1))
  assert batch.indexed == 1 and batch.next_after_block is not None
  assert batch.next_after_block == image.id
  assert not (await LexicalRetrievalManager.retrieve_local("bounded extraction")).matches
  await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(after_block=batch.next_after_block, max_records=1)
  )
  assert (await LexicalRetrievalManager.retrieve_local("bounded extraction")).matches


async def test_late_sweep_cannot_reopen_a_cancelled_attempt(
  monkeypatch, image_for_extraction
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
  late = await LexicalRetrievalManager.maintain(materialize_missing=False)
  assert late.indexed == 0 and late.deferred == 1
  await LexicalRetrievalManager.maintain()
  assert calls == 1
  found = await LexicalRetrievalManager.retrieve_local("image")
  assert [m.block.id for m in found.matches] == [image_for_extraction.id]


async def test_other_candidate_relations_cannot_hide_a_new_media_request():
  from inkcre_core.schemas.organization import MediaInterpretationDiagnostic

  with TestSession() as db, db.begin():
    media, *others = seed_blocks(
      [BlockForm(resolver="core.image.v1", content="image")]
      + [BlockForm(resolver="core.text.v1", content=f"other {i}") for i in range(6)],
      db,
    )
  assert media.id is not None and media.updated_at is not None
  await MediaInterpretationBehaviorResolver.record_candidate(media.id)
  with TestSession() as db, db.begin():
    for other in others:
      assert other.id is not None
      seed_relation(media.id, other.id, media_interpretation.CANDIDATE_RELATION, db)
  await media_interpretation._record_deferred(
    media,
    MediaInterpretationDiagnostic(
      block=media.id, modality="image", outcome="failed", reason="http_404"
    ),
    attempt_started_at=media.updated_at,
  )
  assert not any(
    edge.content.startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
    for edge in read_relations(media.id, include_in=False)
  )
