"""Opt-in L3 video organization through real storage, Jobs and providers."""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import av
import httpx
import pytest
import sqlalchemy

from inkcre_core.business.ai import AIManager
from inkcre_core.business.ai.dialects.openai_compatible import INLINE_MEDIA_MAX_BYTES
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupProvider,
)
from inkcre_core.business.info_base.resolver.video_media import (
  extract_audio_chunks,
  format_timestamped_subtitles,
  parse_subtitles,
)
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
  ChatCapability,
  OCRCapability,
  TextContentPart,
  ToolResultMessage,
  TranscriptionCapability,
  UserMessage,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.job import JobModel, JobStatus
from tests.database import TestSession

from .video_assets import CAPTURE_TOPICS, nasa_assets, render_slides, sintel_asset


REQUIRED_ENVIRONMENT = (
  "INKCRE_TEST_DATABASE_URL",
  "INKCRE_ACCEPTANCE_AI_API_KEY",
  "INKCRE_ACCEPTANCE_AI_BASE_URL",
  "INKCRE_ACCEPTANCE_OPENSUBTITLES_API_KEY",
)
MODEL_DEFAULTS = {
  "chat": "qwen3.5-omni-flash",
  "asr": "qwen3.5-omni-flash",
  "ocr": "qwen3.5-omni-flash",
}
ROLES = ("subtitle", "transcript", "text", "interpretation")
TIMESTAMP = re.compile(r"^\[\d{2,}:[0-5]\d\] ", re.MULTILINE)
GPM_CONCEPTS = ("flight software", "spacecraft", "gpm", "goddard", "tanegashima")

pytestmark = [
  pytest.mark.acceptance,
  pytest.mark.usefixtures("job_execution"),
  pytest.mark.skipif(
    not all(os.getenv(name) for name in REQUIRED_ENVIRONMENT),
    reason="requires disposable PostgreSQL and Model Studio and OpenSubtitles credentials",
  ),
]


@dataclass
class ProviderCalls:
  ai: dict[str, list[str]] = field(default_factory=lambda: {"asr": [], "ocr": []})
  chat: list[dict[str, Any]] = field(default_factory=list)
  subtitles: list[dict[str, Any]] = field(default_factory=list)


class SubtitleTransport(httpx.AsyncHTTPTransport):
  """Observe the production lookup's real HTTPS requests without retaining URLs."""

  def __init__(self, calls: ProviderCalls) -> None:
    super().__init__()
    self._calls = calls

  async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
    official = request.url.host in {"api.opensubtitles.com", "vip-api.opensubtitles.com"}
    route = request.url.path.removeprefix("/api/v1/")
    endpoint = (
      route if official and route in {"subtitles", "login", "download"} else "subtitle_file"
    )
    event: dict[str, Any] = {"endpoint": endpoint}
    if official:
      event["host"] = request.url.host
    if endpoint == "subtitles":
      event["mode"] = "moviehash" if "moviehash" in request.url.params else "query"
    elif endpoint == "download":
      event["file_id"] = json.loads(request.content)["file_id"]
    elif endpoint == "subtitle_file":
      assert "api-key" not in request.headers and "authorization" not in request.headers
    self._calls.subtitles.append(event)
    response = await super().handle_async_request(request)
    event["status"] = response.status_code
    if endpoint == "subtitles" and response.is_success:
      await response.aread()
      event["hits"] = len(response.json()["data"])
    return response


@pytest.fixture(scope="module")
def model_studio_slot():
  """Spread the real requests across the provider's minute-based quota."""
  next_slot = 0.0

  async def wait() -> None:
    nonlocal next_slot
    now = time.monotonic()
    slot = max(now, next_slot)
    next_slot = slot + 2
    if slot > now:
      await asyncio.sleep(slot - now)

  return wait


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, model_studio_slot) -> ProviderCalls:
  calls = ProviderCalls()

  def observe(operation, channel):
    async def measured(model, part, **options):
      await model_studio_slot()
      try:
        result = await operation(model, part, **options)
      except Exception as error:
        calls.ai[channel].append(type(error).__name__)
        raise
      calls.ai[channel].append("text" if result.text else "empty")
      return result

    return measured

  monkeypatch.setattr(AIManager, "transcribe", observe(AIManager.transcribe, "asr"))
  monkeypatch.setattr(AIManager, "ocr", observe(AIManager.ocr, "ocr"))
  chat = AIManager.chat

  async def observed_chat(model, messages, *args, **kwargs):
    await model_studio_slot()
    event: dict[str, Any] = {}
    calls.chat.append(event)
    if isinstance(last := messages[-1], ToolResultMessage):
      event["tool_results"] = ["error" if item.is_error else "ok" for item in last.results]
    elif isinstance(last, UserMessage) and isinstance(
      part := last.content[0], TextContentPart
    ):
      payload = json.loads(part.text)
      if video := payload.get("video_block"):
        event["video"] = video["id"]
        event["keyframes_ms"] = video["facts"]["keyframe_timestamps_ms"]
    try:
      result = await chat(model, messages, *args, **kwargs)
    except Exception as error:
      event["error"] = type(error).__name__
      raise
    event["record_tool_calls"] = sum(
      call.tool == RECORD_VIDEO_ORGANIZATION_TOOL for call in result.tool_calls
    )
    event["assistant_text_chars"] = len(result.content or "")
    return result

  monkeypatch.setattr(AIManager, "chat", observed_chat)
  monkeypatch.setattr(
    video_evidence,
    "OpenSubtitlesLookupProvider",
    lambda config: OpenSubtitlesLookupProvider(config, transport=SubtitleTransport(calls)),
  )
  return calls


@pytest.fixture(scope="module")
def models() -> dict[str, str]:
  return {
    role: os.getenv(f"INKCRE_ACCEPTANCE_VIDEO_{role.upper()}_MODEL", default)
    for role, default in MODEL_DEFAULTS.items()
  }


@pytest.fixture(scope="module")
def evidence(models) -> Iterator[dict[str, Any]]:
  result: dict[str, Any] = {"models": models, "scenarios": {}}
  yield result["scenarios"]
  if output := os.getenv("INKCRE_ACCEPTANCE_VIDEO_EVIDENCE_PATH"):
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    for name in (
      "INKCRE_ACCEPTANCE_AI_API_KEY",
      "INKCRE_ACCEPTANCE_OPENSUBTITLES_API_KEY",
      "INKCRE_ACCEPTANCE_OPENSUBTITLES_USERNAME",
      "INKCRE_ACCEPTANCE_OPENSUBTITLES_PASSWORD",
      "INKCRE_TEST_DATABASE_URL",
    ):
      if value := os.getenv(name):
        assert value not in rendered, "Evidence contains an environment credential"
    Path(output).write_text(rendered, encoding="utf-8")


def _reset_graph() -> None:
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text(
        "TRUNCATE TABLE inkcre.block_lexical_records, inkcre.jobs, inkcre.crons, "
        "inkcre.relations, inkcre.blocks, inkcre.storage_blobs CASCADE"
      )
    )
    db.commit()


@pytest.fixture
def video_agent(async_runner, models):
  _reset_graph()
  register_core_resolvers()
  register_core_organization_behaviors()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  async_runner.run(AIManager.sync_dialects_async())
  async_runner.run(JobManager.sync_job_types())
  keys = (VIDEO_ORGANIZATION_CONFIG_KEY, MEDIA_INTERPRETATION_CONFIG_KEY)
  with TestSession() as db:
    assert all(db.get(DeploymentConfigModel, key) is None for key in keys)
    provider = AIProviderModel(
      name="L3 live video Model Studio",
      dialect="core.alibaba-model-studio.v1",
      config={
        "api_key": os.environ["INKCRE_ACCEPTANCE_AI_API_KEY"],
        "base_url": os.environ["INKCRE_ACCEPTANCE_AI_BASE_URL"],
      },
    )
    db.add(provider)
    db.flush()
    assert provider.id is not None
    capabilities = {
      "chat": ChatCapability(
        input_modalities=("text", "image"),
        output_modalities=("text",),
        features=("tool_calling",),
      ),
      "asr": TranscriptionCapability(
        input_modalities=("audio",), output_modalities=("text",)
      ),
      "ocr": OCRCapability(input_modalities=("image",), output_modalities=("text",)),
    }
    rows = {}
    for native_id in dict.fromkeys(models.values()):
      row = AIModelModel(
        provider=provider.id,
        native_model_id=native_id,
        capabilities=tuple(
          capabilities[role]
          for role, configured in models.items()
          if native_id == configured
        ),
      )
      db.add(row)
      rows[native_id] = row
    db.flush()
    agent = AgentDefinitionModel(
      name="L3 live video organization",
      model=_id(rows[models["chat"]].id),
      system_prompt=(
        "Save the interpretation by calling record_video_organization in your first reply. "
        "Put the English Markdown title, sections, concrete observations and uncertainty "
        "in the Tool's markdown argument. Attribute only supported claims to sources. "
        "Omit events or identities that the supplied evidence cannot establish, including "
        "how a story ends if the ending is not shown. "
        "Use the exact video ID from the request. "
        "If the request includes a previous interpretation ID, write a fresh synthesis "
        "and pass that ID as previous_interpretation_block_id. "
        "Once the Tool succeeds, reply with a short confirmation."
      ),
      tools=(RECORD_VIDEO_ORGANIZATION_TOOL,),
      tool_choice="auto",
      max_model_calls_per_turn=3,
    )
    db.add(agent)
    db.commit()

  try:
    username = os.getenv("INKCRE_ACCEPTANCE_OPENSUBTITLES_USERNAME")
    password = os.getenv("INKCRE_ACCEPTANCE_OPENSUBTITLES_PASSWORD")
    assert bool(username) == bool(password), (
      "Supply both optional OpenSubtitles login fields"
    )
    async_runner.run(
      DeploymentConfigService.replace(
        VIDEO_ORGANIZATION_CONFIG_KEY,
        VIDEO_ORGANIZATION_CONFIG_SCHEMA,
        {
          "agent": _id(agent.id),
          "asr_model": _id(rows[models["asr"]].id),
          "ocr_model": _id(rows[models["ocr"]].id),
          "subtitle_lookup": {
            "api_key": os.environ["INKCRE_ACCEPTANCE_OPENSUBTITLES_API_KEY"],
            "username": username,
            "password": password,
            "languages": ["en"],
          },
        },
      )
    )
    assert async_runner.run(VideoOrganizationBehaviorResolver.can_run_automatic())
    yield _id(agent.id)
  finally:
    _reset_graph()
    with TestSession() as db:
      for key in keys:
        if (record := db.get(DeploymentConfigModel, key)) is not None:
          db.delete(record)
      db.delete(agent)
      db.flush()
      for row in rows.values():
        db.delete(row)
      db.flush()
      db.delete(provider)
      db.commit()


@pytest.fixture(scope="module")
def nasa(tmp_path_factory):
  return nasa_assets(tmp_path_factory.mktemp("nasa"))


def _id(value: int | None) -> int:
  assert value is not None
  return value


def _inspect(path: Path) -> dict[str, Any]:
  with av.open(str(path)) as video:
    assert video.duration is not None
    return {
      "name": path.name,
      "bytes": path.stat().st_size,
      "duration_ms": video.duration // 1000,
      "streams": [stream.type for stream in video.streams],
      "encoded_video_frames": video.streams.video[0].frames or None,
    }


async def _store(
  path: Path, *, title: str | None = None, srt: bytes | None = None
) -> tuple[int, list[dict[str, Any]]]:
  async with graph_uow() as uow:
    storage = StorageManager.from_record(await uow.storage.get(-4))
    assert isinstance(storage, WritableStorage)
    pointer = await storage.create_content(path.read_bytes(), uow.storage)
    video = await uow.blocks.create(
      BlockForm(resolver="core.video.v1", storage=-4, content=pointer)
    )
    edges: list[dict[str, Any]] = []
    if title is not None:
      parent = await uow.blocks.create(
        BlockForm(resolver="core.text.v1", content=json.dumps({"title": title}))
      )
      relation = await uow.relations.create(_id(parent.id), _id(video.id), "attachment")
      edges.append(
        {"id": relation.id, "from": parent.id, "to": video.id, "role": "attachment"}
      )
      if srt is not None:
        pointer = await storage.create_content(srt, uow.storage)
        sibling = await uow.blocks.create(
          BlockForm(resolver="core.file.v1", storage=-4, content=pointer)
        )
        relation = await uow.relations.create(
          _id(parent.id), _id(sibling.id), "Captions.srt"
        )
        edges.append(
          {
            "id": relation.id,
            "from": parent.id,
            "to": sibling.id,
            "role": "Captions.srt",
            "resolver": sibling.resolver,
            "storage": sibling.storage,
          }
        )
    return _id(video.id), edges


async def _job(job_type: str, parameters: dict[str, Any]) -> JobModel:
  job = await JobManager.create(job_type, parameters)
  job_id = _id(job.id)
  assert await JobManager.run(job_id)
  with TestSession() as db:
    persisted = db.get(JobModel, job_id)
  assert persisted is not None
  assert persisted.status == JobStatus.FINISHED, (job_id, persisted.status)
  return persisted


def _job_evidence(job: JobModel) -> dict[str, Any]:
  return {"id": job.id, "type": job.type, "status": job.status.value}


async def _graph(video: int) -> dict[str, list[dict[str, Any]]]:
  graph: dict[str, list[dict[str, Any]]] = {}
  async with graph_uow() as uow:
    for role in ROLES:
      rows = await uow.relations.get_outgoing_blocks((video,), role)
      graph[role] = [
        {
          "edge": edge.id,
          "from": video,
          "id": child.id,
          "resolver": child.resolver,
          "content": child.content,
        }
        for edge, child in sorted(rows, key=lambda row: _id(row[0].id))
      ]
  return graph


def _faithful(graph, role: str) -> str:
  (child,) = graph[role]
  assert child["resolver"] == "core.text.v1"
  assert TIMESTAMP.search(child["content"])
  return child["content"]


def _markdown(child, concepts: tuple[str, ...], *, minimum: int = 2) -> str:
  assert child["resolver"] == "core.markdown.v1"
  text = child["content"]
  assert re.search(r"^#{1,6} \S", text, re.MULTILINE)
  assert len(text.split()) >= 30
  assert sum(concept in text.casefold() for concept in concepts) >= minimum
  return text


def _successful_recognition(calls: list[str]) -> None:
  assert calls and set(calls) <= {"text", "empty"}, calls


@pytest.mark.usefixtures("video_agent")
def test_embedded_subtitle_is_organized_and_recalled(async_runner, nasa, calls, evidence):
  async def scenario():
    video_path = nasa[0]
    media = _inspect(video_path)
    assert {"video", "audio", "subtitle"} <= set(media["streams"])
    video, _ = await _store(video_path)
    job = await _job(EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": video})
    graph = await _graph(video)
    assert "flight software" in _faithful(graph, "subtitle").casefold()
    assert not graph["transcript"] and not calls.ai["asr"]
    _successful_recognition(calls.ai["ocr"])
    if graph["text"]:
      _faithful(graph, "text")
    assert len(graph["interpretation"]) == 1, calls.chat
    (interpretation,) = graph["interpretation"]
    _markdown(interpretation, GPM_CONCEPTS)
    maintained = await LexicalRetrievalManager.maintain()
    assert maintained.failed == 0 and maintained.unavailable == 0
    recalled = await LexicalRetrievalManager.retrieve_local("flight software")
    match_ids = [match.block.id for match in recalled.matches]
    assert {graph["subtitle"][0]["id"], interpretation["id"]} <= set(match_ids)
    evidence["embedded_subtitle"] = {
      "input": media,
      "job": _job_evidence(job),
      "graph": graph,
      "lexical_recall": {"query": "flight software", "block_ids": match_ids},
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_spoken_video_uses_real_asr_chunks(async_runner, nasa, calls, evidence):
  async def scenario():
    video_path = nasa[1]
    media = _inspect(video_path)
    assert sorted(media["streams"]) == ["audio", "video"]
    chunks = extract_audio_chunks(video_path.read_bytes())
    assert len(chunks) >= 2
    video, _ = await _store(video_path)
    job = await _job(EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": video})
    graph = await _graph(video)
    assert not graph["subtitle"]
    transcript = _faithful(graph, "transcript")
    assert sum(concept in transcript.casefold() for concept in GPM_CONCEPTS) >= 2
    assert len(TIMESTAMP.findall(transcript)) >= 2
    assert calls.ai["asr"] == ["text"] * len(chunks)
    _markdown(graph["interpretation"][0], GPM_CONCEPTS)
    evidence["spoken_asr"] = {
      "input": media,
      "job": _job_evidence(job),
      "graph": graph,
      "audio_chunks": [
        {"start_ms": c.start_ms, "end_ms": c.end_ms, "mime_type": c.mime_type}
        for c in chunks
      ],
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_silent_slides_run_deduplicated_ocr(async_runner, tmp_path, calls, evidence):
  async def scenario():
    video_path = render_slides(tmp_path / "briefing.mp4")
    media = _inspect(video_path)
    assert media["streams"] == ["video"]
    video, _ = await _store(video_path)
    job = await _job(EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": video})
    graph = await _graph(video)
    assert not graph["subtitle"] and not graph["transcript"] and not calls.ai["asr"]
    text = _faithful(graph, "text").casefold()
    assert all(concept in text for concept in ("telemetry", "checksum", "handoff"))
    assert calls.ai["ocr"] == ["text"] * 3
    assert len(TIMESTAMP.findall(text)) == 3 < media["encoded_video_frames"]
    _markdown(
      graph["interpretation"][0], ("telemetry", "validation", "handoff", "ground station")
    )
    evidence["silent_slides"] = {
      "input": media,
      "job": _job_evidence(job),
      "graph": graph,
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


def test_large_video_automatic_linked_srt_and_revision(  # noqa: PLR0913
  async_runner, nasa, video_agent, tmp_path, calls, evidence
):
  async def scenario():
    video_path, srt = nasa[2:]
    media = _inspect(video_path)
    assert media["bytes"] > 7.5 * 1024**2 > INLINE_MEDIA_MAX_BYTES
    assert media["streams"] == ["video"]
    decoy, _ = await _store(render_slides(tmp_path / "unmarked-briefing.mp4"))
    video, links = await _store(video_path, title="NASA GPM", srt=srt)
    candidate = await VideoOrganizationBehaviorResolver.record_candidate(video)
    first = await _job(AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE, {"max_seeds": 3})
    initial = await _graph(video)
    assert "flight software" in _faithful(initial, "subtitle").casefold()
    assert initial["subtitle"][0]["content"] == format_timestamped_subtitles(
      parse_subtitles(srt)
    )
    assert not initial["transcript"]
    (previous,) = initial["interpretation"]
    _markdown(previous, GPM_CONCEPTS)
    discovered = await _graph(decoy)
    (unmarked,) = discovered["interpretation"]
    _markdown(unmarked, ("telemetry", "validation", "handoff"))
    # The earlier unmarked Block is discovered after the nominated Block.
    assert decoy < video and previous["id"] < unmarked["id"]
    before = {name: list(statuses) for name, statuses in calls.ai.items()}
    chat_before = list(calls.chat)
    repeat = await _job(AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE, {"max_seeds": 3})
    assert await _graph(video) == initial and calls.ai == before
    assert await _graph(decoy) == discovered and calls.chat == chat_before

    await DeploymentConfigService.replace(
      MEDIA_INTERPRETATION_CONFIG_KEY,
      MEDIA_INTERPRETATION_CONFIG_SCHEMA,
      {"image_agent": video_agent, "audio_agent": video_agent, "video_agent": video_agent},
    )
    legacy = await _job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    assert legacy.state["selected"] == 0 and await _graph(video) == initial
    revision = await _job(
      EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": video, "recompute": True}
    )
    updated = await _graph(video)
    assert updated["subtitle"] == initial["subtitle"]
    old, new = updated["interpretation"]
    assert old == previous and new["id"] != previous["id"]
    _markdown(new, GPM_CONCEPTS)
    async with graph_uow() as uow:
      (edited,) = await uow.relations.get_endpoint_page(
        (previous["id"],), endpoint="from", contents=("edited",), limit=2
      )
    assert edited.to_ == new["id"]
    evidence["large_linked_srt"] = {
      "input": media,
      "attachments": links,
      "candidate": candidate.model_dump(mode="json"),
      "jobs": [_job_evidence(job) for job in (first, repeat, legacy, revision)],
      "automatic_replay_unchanged": True,
      "unmarked_discovery": discovered,
      "legacy_media_selected": legacy.state["selected"],
      "graph": updated,
      "edited": {"id": edited.id, "from": edited.from_, "to": edited.to_},
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_opensubtitles_real_download_and_personal_capture_rejection(
  async_runner, tmp_path, calls, evidence
):
  async def scenario():
    movie_path = sintel_asset()
    movie_media = _inspect(movie_path)
    assert "subtitle" not in movie_media["streams"]
    assert 880_000 <= movie_media["duration_ms"] <= 900_000
    movie, movie_links = await _store(movie_path, title="Sintel")
    movie_job = await _job(EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": movie})
    movie_graph = await _graph(movie)
    assert len(TIMESTAMP.findall(_faithful(movie_graph, "subtitle"))) >= 10
    assert len(movie_graph["interpretation"]) == 1, calls.chat
    (visual_samples,) = [
      call["keyframes_ms"] for call in calls.chat if call.get("video") == movie
    ]
    assert visual_samples[-1] >= movie_media["duration_ms"] * 0.8
    _markdown(movie_graph["interpretation"][0], ("sintel", "dragon", "scales", "journey"))
    assert not movie_graph["transcript"] and not calls.ai["asr"]
    positive_requests = list(calls.subtitles)
    assert any(
      event.get("mode") == "moviehash" and event["status"] == 200
      for event in positive_requests
    )
    assert any(
      event.get("mode") == "query" and event["status"] == 200 for event in positive_requests
    )
    assert any(
      event["endpoint"] == "download" and event["status"] == 200
      for event in positive_requests
    )
    assert any(
      event["endpoint"] == "subtitle_file" and event["status"] == 200
      for event in positive_requests
    )

    capture_path = render_slides(
      tmp_path / "Screen Recording 2026-12-05.mp4", CAPTURE_TOPICS
    )
    capture_media = _inspect(capture_path)
    assert capture_media["streams"] == ["video"] and capture_media["duration_ms"] < 60_000
    capture, capture_links = await _store(capture_path, title=capture_path.name)
    capture_job = await _job(EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE, {"block": capture})
    capture_graph = await _graph(capture)
    assert not capture_graph["subtitle"]
    assert "meeting checklist" in _faithful(capture_graph, "text").casefold()
    assert len(capture_graph["interpretation"]) == 1, calls.chat
    _markdown(capture_graph["interpretation"][0], ("desktop", "meeting", "checklist"))
    negative_requests = calls.subtitles[len(positive_requests) :]
    assert negative_requests
    assert all(event.get("mode") == "moviehash" for event in negative_requests)
    assert negative_requests[-1]["status"] == 200
    assert negative_requests[-1]["hits"] == 0
    evidence["opensubtitles"] = {
      "movie": {
        "input": movie_media,
        "attachments": movie_links,
        "job": _job_evidence(movie_job),
        "graph": movie_graph,
        "requests": positive_requests,
      },
      "personal_capture": {
        "input": capture_media,
        "attachments": capture_links,
        "job": _job_evidence(capture_job),
        "graph": capture_graph,
        "requests": negative_requests,
      },
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())
