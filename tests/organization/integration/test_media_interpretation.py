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
from yarl import URL

import inkcre_core.business.organization_job  # noqa: F401  # exact Job registration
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
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.business.info_base.storage import (
  PostgreSQLBinaryStorage,
  StorageManager,
)
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager as Lexical
from inkcre_core.business.organization import (
  MediaInterpretationBehaviorResolver as Media,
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
  OCRResult,
  TranscriptionResult,
  TranscriptionSegment,
)
from inkcre_core.schemas.cron import CronForm
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from tests.database import (
  TestSession,
  read_relations,
  seed_block_ids,
  seed_blocks,
  seed_relation,
)

from tests.media import store_media
from tests.jobs import execute_job, run_job
from tests.agent.runtime import script_model
from .media import children, save_interpretation

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("media_graph")]


@pytest.mark.parametrize(
  ("mime", "role"), [("image/png", "text"), ("audio/wav", "transcript")]
)
async def test_materialization_reuses_and_only_appends_changes(
  media_pair, monkeypatch, mime, role
):
  image, audio = media_pair
  media = image if role == "text" else audio
  assert media.id is not None
  service = ResolverManager.get(media)
  if role == "text":
    await DeploymentConfigService.replace(
      IMAGE_RESOLVER_CONFIG_KEY, IMAGE_RESOLVER_CONFIG_SCHEMA, {"text_model": 1}
    )
    extract = AsyncMock(
      side_effect=[
        OCRResult(text=t)
        for t in ("NO_VISIBLE_TEXT", "  Line A\nLine B  ", "Line A\nLine B", "Updated")
      ]
    )
    monkeypatch.setattr(AIManager, "ocr", extract)
    await service.materialize_lexical_children()
    assert not children(media.id, role)
    extract.reset_mock()
    initial = "Line A\nLine B"
  else:
    await DeploymentConfigService.replace(
      AUDIO_RESOLVER_CONFIG_KEY, AUDIO_RESOLVER_CONFIG_SCHEMA, {"transcript_model": 1}
    )
    initial = "spoken line"
    segment = TranscriptionSegment(start_ms=0, end_ms=1000, text=initial)
    speech = TranscriptionResult(text="", segments=(segment,))
    extract = AsyncMock(side_effect=[speech, speech, TranscriptionResult(text="Updated")])
    monkeypatch.setattr(AIManager, "transcribe", extract)

  await service.get_text(context="lexical")
  extract.assert_not_awaited()
  await service.materialize_lexical_children()
  await service.materialize_lexical_children()
  extract.assert_awaited_once()
  model, part = extract.await_args_list[0].args
  assert (model, part.mime_type) == (1, mime)
  await service.materialize_lexical_children(refresh=True)
  await service.materialize_lexical_children(refresh=True)
  assert [c.content for c in children(media.id, role)] == [initial, "Updated"]


async def test_first_concurrent_candidates_share_one_descriptor():
  ids = seed_block_ids(
    BlockForm(resolver="core.image.v1", content=str(i)) for i in range(3)
  )

  assert await _shared.candidate_seed_ids(Media.__rsotype__, 3) == ()
  async with graph_uow() as uow:
    assert await uow.blocks.find_content(Media.__rsotype__, "") is None

  marked = await asyncio.gather(*(Media.record_candidate(key) for key in ids * 2))
  assert len({item.descriptor_block_id for item in marked}) == 1
  assert sum(item.created for item in marked) == len(ids)
  assert len({item.relation_id for item in marked}) == len(ids)
  assert set(await _shared.candidate_seed_ids(Media.__rsotype__, 3)) == set(ids)


async def test_pdf_index_and_refresh_use_one_document_for_text_and_metadata(
  semantic_content_assets: Path,
) -> None:
  content = (semantic_content_assets / "document.pdf").read_bytes()
  block = await store_media("core.pdf.v1", content)
  await Lexical.maintain(materialize_missing=False)
  (hit,) = (await Lexical.retrieve_local("authoritative write-ahead log")).matches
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


@pytest.fixture
async def media_pair(semantic_content_assets):
  return (
    await store_media(
      "core.image.v1", (semantic_content_assets / "image.png").read_bytes()
    ),
    await store_media(
      "core.audio.v1", (semantic_content_assets / "audio.wav").read_bytes()
    ),
  )


async def test_media_textualization_interpretation_and_lexical_recall(
  job_execution, media_agent, monkeypatch, media_pair
):
  agent_id, model_id = media_agent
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
    MEDIA_INTERPRETATION_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_SCHEMA,
    {
      "image_agent": agent_id,
      "audio_agent": 2**62,
      "video_agent": agent_id,
    },
  )

  image, audio = media_pair
  assert image.id is not None and audio.id is not None
  ocr = AsyncMock(return_value=OCRResult(text="optical flight software checklist"))
  speech = AsyncMock(return_value=TranscriptionResult(text="spoken verification gate"))
  monkeypatch.setattr(AIManager, "ocr", ocr)
  monkeypatch.setattr(AIManager, "transcribe", speech)
  chat = script_model(
    monkeypatch,
    save_interpretation(image.id, "orbital integration strategy"),
    AssistantMessage(content="complete"),
  )

  # Automatic indexing must not consume permission for paid extraction.
  assert (await Lexical.maintain(materialize_missing=False)).indexed == 2
  assert not await Lexical.has_missing_or_stale_projection()
  assert not ocr.await_count and not speech.await_count
  limited = await Lexical.maintain(LexicalMaintenanceOptions(max_records=1))
  assert limited.next_after_block == image.id
  assert ocr.await_count == 1 and not speech.await_count
  assert not children(audio.id, "transcript")
  for operation in (Lexical.maintain, Lexical.rebuild):
    report = await operation(LexicalMaintenanceOptions(max_records=30, scan_page_size=3))
    assert report.failed == report.unavailable == 0
    for parent, role, clue in (
      (image.id, "text", ocr.return_value.text),
      (audio.id, "transcript", speech.return_value.text),
    ):
      (child,) = children(parent, role)
      result = await Lexical.retrieve_local(clue)
      assert result.matches[0].block.id == child.id
    assert ocr.await_count == speech.await_count == 1
    assert ocr.await_args_list[0].args[0] == speech.await_args_list[0].args[0] == model_id

  await JobManager.sync_job_types()
  cron = await CronManager.create(
    CronForm(schedule="* * * * *", job_type=MEDIA_INTERPRETATION_JOB_TYPE)
  )
  assert cron.id
  persisted = await run_job(await CronManager.run_now(cron.id))
  assert persisted.state["selected"] == 2
  assert persisted.state["interpreted"] == persisted.state["unavailable"] == 1
  assert persisted.state["failed"] == persisted.state["no_output"] == 0
  assert persisted.state["diagnostics"] == [
    {
      "block": audio.id,
      "modality": "audio",
      "outcome": "unavailable",
      "reason": "agent_not_locally_executable",
    }
  ]
  initial, reply = chat.await_args_list
  assert initial.args[0] == model_id
  assert not reply.args[1][-1].results[0].is_error
  assert not children(audio.id, "interpretation")
  (saved,) = children(image.id, "interpretation")
  assert (await Lexical.maintain()).failed == 0
  (match,) = (await Lexical.retrieve_local("orbital integration strategy")).matches
  assert match.block.id == saved.id

  second = await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
  assert second.state["selected"] == second.state["unavailable"] == 1


async def test_media_job_scan_advances_past_failed_first_batch(
  job_execution, configured_media, monkeypatch, caplog
):
  url = URL("https://media.invalid/image?signature=secret-value")
  request = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
  *images, video, interpretation = seed_block_ids(
    [
      *(BlockForm(resolver="core.image.v1", content=f"image {i}") for i in range(20)),
      BlockForm(resolver="core.video.v1", content="video"),
      "interpretation",
    ]
  )
  await Media.record_candidate(video)

  async def run_agent(block, agent):
    if block.id == video:
      seed_relation(video, interpretation, "interpretation")
      return "completed"
    if block.id == images[2]:
      raise ValueError("corrupt image")
    raise aiohttp.ClientResponseError(
      request, (), status=403 if block.id == images[1] else 404
    )

  monkeypatch.setattr(media_interpretation, "_run_agent", run_agent)
  # Capture this module's records independently of process-wide logging configuration.
  logger = logging.Logger(media_interpretation.__name__)
  logger.addHandler(caplog.handler)
  monkeypatch.setattr(media_interpretation, "logger", logger)

  default = await media_interpretation._candidates(None)
  assert [block.id for block in default] == [video, *images[:-1]]

  await JobManager.sync_job_types()
  first = (await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {"after_block": 0})).state
  assert first["selected"] == first["failed"] == 20
  assert first["next_after_block"] == images[-1]
  assert [d["block"] for d in first["diagnostics"]] == images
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
  assert [block.id for block in children(video, "interpretation")] == [interpretation]


async def test_automatic_media_job_defers_permanent_and_abstained_items(
  job_execution, configured_media, monkeypatch
):
  url = URL("https://media.invalid/item")
  request = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
  dead_404, transient_503, abstained_video, _, interp_ok, interp_retried = seed_block_ids(
    [
      BlockForm(resolver="core.image.v1", content="dead"),
      BlockForm(resolver="core.image.v1", content="transient"),
      BlockForm(resolver="core.video.v1", content="abstained"),
      BlockForm(resolver="core.image.v1", content="ok"),
      "ok interpretation",
      "retried interpretation",
    ]
  )

  succeed_abstained = False
  attempts: list[int] = []

  async def run_agent(block, agent, *, recompute=False, previous=None):
    del agent, recompute, previous
    assert block.id is not None
    attempts.append(block.id)
    if block.id == dead_404:
      raise aiohttp.ClientResponseError(request, (), status=404)
    if block.id == transient_503:
      raise aiohttp.ClientResponseError(request, (), status=503)
    if block.id == abstained_video and not succeed_abstained:
      return "abstained"
    target = interp_retried if block.id == abstained_video else interp_ok
    seed_relation(block.id, target, "interpretation")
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
  assert attempts == [transient_503]

  # Re-marking releases the abstained item for one more automatic attempt.
  await Media.record_candidate(abstained_video)
  attempts.clear()
  await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
  assert attempts == [abstained_video, transient_503]

  # Editing a dead link releases it without reopening the fresh abstention.
  await BlockService.edit_block(dead_404, content="replacement")
  attempts.clear()
  await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {})
  assert set(attempts) == {dead_404, transient_503}

  # Explicit retry_deferred includes deferred items; succeeding clears deferral.
  succeed_abstained = True
  attempts.clear()
  retried = (
    await execute_job(MEDIA_INTERPRETATION_JOB_TYPE, {"retry_deferred": True})
  ).state
  assert set(attempts) == {dead_404, transient_503, abstained_video}
  assert retried["interpreted"] == 1
  assert children(abstained_video, "interpretation")
  assert not any(
    edge.content.startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
    for edge in read_relations(abstained_video, include_in=False)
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
  semantic_content_assets, media_pair
):
  video = await store_media(
    "core.video.v1", (semantic_content_assets / "video-subtitled.mkv").read_bytes()
  )
  report = await Lexical.maintain(materialize_missing=False)
  assert report.indexed == 3
  await Lexical.maintain()
  assert video.id
  (subtitle,) = children(video.id, "subtitle")
  result = await Lexical.retrieve_local("Flight software integration rehearsal")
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
    Lexical.maintain(LexicalMaintenanceOptions(scan_page_size=1))
  )
  try:
    async with asyncio.timeout(5):
      await started.wait()
      found = await Lexical.retrieve_local("already readable")
      assert [m.block.id for m in found.matches] == [text.id]
      metadata = await Lexical.retrieve_local("image")
      assert [m.block.id for m in metadata.matches] == [image.id]
      await Lexical.maintain()
  finally:
    release.set()
    await maintenance
  await Lexical.maintain()
  assert calls == 1
  await Lexical.rebuild()
  assert calls == 2


@pytest.mark.parametrize("missing", ["storage", "resolver"])
async def test_peer_without_source_handler_leaves_extraction_for_another_peer(
  monkeypatch, image_for_extraction, missing
):
  image = image_for_extraction
  await Lexical.maintain(materialize_missing=False)
  extract = AsyncMock(return_value=OCRResult(text="another peer transcribed this"))
  monkeypatch.setattr(AIManager, "ocr", extract)
  with patch.object(
    PostgreSQLBinaryStorage,
    "read_content",
    autospec=True,
    side_effect=PostgreSQLBinaryStorage.read_content,
  ) as read:
    with monkeypatch.context() as peer:
      if missing == "storage":
        peer.delitem(StorageManager._STORAGE_CLASSES, "postgresql_binary")
        reason = "storage_unavailable"
      else:
        peer.delitem(ResolverManager.RESOLVER_CLS, "core.image.v1")
        reason = "unsupported_lexical_text"
      unavailable = await Lexical.maintain()
      assert unavailable.unavailable == 1 and unavailable.failed == 0
      assert unavailable.diagnostics[0].reason == reason
      assert (read.await_count, extract.await_count) == (0, 0)
    await Lexical.maintain()
    await Lexical.maintain()
    assert (read.await_count, extract.await_count) == (1, 1)
  assert len(children(image.id, "text")) == 1
  assert (await Lexical.retrieve_local("transcribed")).matches


async def test_legacy_writer_invalidates_shallow_projection(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction
  await Lexical.maintain(materialize_missing=False)
  # A pre-marker Peer replaces the projection without knowing about shallow_projection_at.
  with TestSession.begin() as db:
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
  await Lexical.maintain()
  assert (await Lexical.retrieve_local("legacy image")).matches


async def test_extraction_cannot_attach_stale_text_after_an_edit(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def edit_during_call(_cls, *args, **kwargs):
    async with graph_uow() as uow:
      await uow.blocks.edit_block(image.id, "replacement", "core.text.v1", None)
    return OCRResult(text="outdated transcript")

  monkeypatch.setattr(AIManager, "ocr", classmethod(edit_during_call))
  await Lexical.maintain()
  assert not children(image.id, "text")
  await Lexical.maintain()
  assert (await Lexical.retrieve_local("replacement")).matches


async def test_child_uses_next_batch_when_parent_exhausts_budget(
  monkeypatch, image_for_extraction
):
  image = image_for_extraction

  async def extract(_cls, *args, **kwargs):
    return OCRResult(text="bounded extraction")

  monkeypatch.setattr(AIManager, "ocr", classmethod(extract))
  batch = await Lexical.maintain(LexicalMaintenanceOptions(max_records=1))
  assert batch.indexed == 1 and batch.next_after_block is not None
  assert batch.next_after_block == image.id
  assert not (await Lexical.retrieve_local("bounded extraction")).matches
  await Lexical.maintain(
    LexicalMaintenanceOptions(after_block=batch.next_after_block, max_records=1)
  )
  assert (await Lexical.retrieve_local("bounded extraction")).matches


async def test_late_sweep_cannot_reopen_a_cancelled_attempt(
  monkeypatch, image_for_extraction
):
  calls = 0
  project = Lexical._project

  async def cancelled(_cls, *args, **kwargs):
    nonlocal calls
    calls += 1
    raise asyncio.CancelledError

  async def delay_auto_write(block, *, materialize_missing):
    projection = await project(block, materialize_missing=materialize_missing)
    if not materialize_missing:
      with pytest.raises(asyncio.CancelledError):
        await Lexical.maintain()
    return projection

  monkeypatch.setattr(AIManager, "ocr", classmethod(cancelled))
  monkeypatch.setattr(Lexical, "_project", staticmethod(delay_auto_write))
  late = await Lexical.maintain(materialize_missing=False)
  assert late.indexed == 0 and late.deferred == 1
  await Lexical.maintain()
  assert calls == 1
  found = await Lexical.retrieve_local("image")
  assert [m.block.id for m in found.matches] == [image_for_extraction.id]


async def test_other_candidate_relations_cannot_hide_a_new_media_request():
  from inkcre_core.schemas.organization import MediaInterpretationDiagnostic

  media, *others = seed_blocks(
    [
      BlockForm(resolver="core.image.v1", content="image"),
      *(f"other {i}" for i in range(6)),
    ]
  )
  assert media.id is not None and media.updated_at is not None
  await Media.record_candidate(media.id)
  with TestSession.begin() as db:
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
