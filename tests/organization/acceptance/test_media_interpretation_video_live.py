"""Opt-in L3 media interpretation of video through real storage, Jobs and providers."""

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
import openai
import pytest
import sqlalchemy

from inkcre_core.business.ai import AIOutputContractError, AIManager
from inkcre_core.business.ai.dialects.openai_compatible import INLINE_MEDIA_MAX_BYTES
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import video_faithful
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_SCHEMA,
)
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
from inkcre_core.business.graph_navigation_retrieval.tools import (
  GET_ENTITY_NEIGHBORHOOD_TOOL,
)
from inkcre_core.business.info_base.resolver.tools import RESOLVER_TOOL
from inkcre_core.business.info_base.tools import GET_ENTITIES_TOOL
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  GET_DRAFT_GRAPH_SCHEMA_TOOL,
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  SUBMIT_GRAPH_TOOL,
  MediaInterpretationBehaviorResolver,
  register_core_organization_behaviors,
)
from inkcre_core.business.organization.jobs import (
  EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE,
  MEDIA_INTERPRETATION_JOB_TYPE,
)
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
from inkcre_core.schemas.info_base.block import BlockForm, FileMetadata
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
      for attempt in range(4):
        await model_studio_slot()
        try:
          result = await operation(model, part, **options)
        except openai.RateLimitError:
          if attempt == 3:
            calls.ai[channel].append("RateLimitError")
            raise
          await asyncio.sleep(15 * (attempt + 1))
          continue
        except Exception as error:
          calls.ai[channel].append(type(error).__name__)
          raise
        calls.ai[channel].append("text" if result.text else "empty")
        return result
      raise AssertionError("unreachable")

    return measured

  monkeypatch.setattr(AIManager, "transcribe", observe(AIManager.transcribe, "asr"))
  monkeypatch.setattr(AIManager, "ocr", observe(AIManager.ocr, "ocr"))
  chat = AIManager.chat

  async def observed_chat(model, messages, *args, **kwargs):
    event: dict[str, Any] = {}
    calls.chat.append(event)
    if isinstance(last := messages[-1], ToolResultMessage):
      event["tool_results"] = ["error" if item.is_error else "ok" for item in last.results]
    elif (
      isinstance(last, UserMessage)
      and isinstance(part := last.content[0], TextContentPart)
      and part.text.startswith("{")
    ):
      payload = json.loads(part.text)
      if (video := payload.get("focal_block")) and video["resolver"] == "core.video.v1":
        event["video"] = video["id"]
        event["keyframes_ms"] = video["facts"]["keyframe_timestamps_ms"]
        event["channels"] = payload["faithful_text_channels"]
    result = None
    for attempt in range(4):
      if not os.getenv("INKCRE_ACCEPTANCE_OPENAI_API_KEY"):
        await model_studio_slot()
      try:
        result = await chat(model, messages, *args, **kwargs)
        break
      except openai.RateLimitError:
        if attempt == 3:
          event["error"] = "RateLimitError"
          raise
        event["rate_limit_retries"] = attempt + 1
        await asyncio.sleep(15 * (attempt + 1))
      except AIOutputContractError:
        if attempt == 3:
          event["error"] = "AIOutputContractError"
          raise
        event["invalid_json_retries"] = event.get("invalid_json_retries", 0) + 1
      except Exception as error:
        event["error"] = type(error).__name__
        raise
    assert result is not None
    event["tool_calls"] = [call.tool for call in result.tool_calls]
    page_calls = []
    for tool_call in result.tool_calls:
      raw_calls = tool_call.arguments.get("calls")
      if tool_call.tool != RESOLVER_TOOL or not isinstance(raw_calls, list):
        continue
      for call in raw_calls:
        if isinstance(call, dict) and call.get("method") == "get_text_page":
          arguments = call.get("arguments")
          offset = arguments.get("offset", 0) if isinstance(arguments, dict) else 0
          page_calls.append((call.get("block_id"), offset))
    event["text_page_calls"] = page_calls
    event["submit_graph_calls"] = sum(
      call.tool == SUBMIT_GRAPH_TOOL for call in result.tool_calls
    )
    submitted_edges = [
      rel
      for call in result.tool_calls
      if call.tool == SUBMIT_GRAPH_TOOL
      and isinstance(g := call.arguments.get("graph"), dict)
      and isinstance(rels := g.get("relations"), list)
      for rel in rels
    ]
    if submitted_edges:
      event["submitted_relations"] = submitted_edges
    event["assistant_text_chars"] = len(result.content or "")
    return result

  monkeypatch.setattr(AIManager, "chat", observed_chat)
  monkeypatch.setattr(
    video_faithful,
    "OpenSubtitlesLookupProvider",
    lambda config: OpenSubtitlesLookupProvider(config, transport=SubtitleTransport(calls)),
  )
  return calls


@pytest.fixture(scope="module")
def models() -> dict[str, str]:
  models = {
    role: os.getenv(f"INKCRE_ACCEPTANCE_VIDEO_{role.upper()}_MODEL", default)
    for role, default in MODEL_DEFAULTS.items()
  }
  if os.getenv("INKCRE_ACCEPTANCE_OPENAI_API_KEY"):
    models["chat"] = os.getenv("INKCRE_ACCEPTANCE_OPENAI_MODEL", "gpt-6-luna")
  return models


@pytest.fixture(scope="module")
def run_report(models) -> Iterator[dict[str, Any]]:
  result: dict[str, Any] = {
    "models": models,
    "chat_dialect": (
      "core.openai-responses.v1"
      if os.getenv("INKCRE_ACCEPTANCE_OPENAI_API_KEY")
      else "core.alibaba-model-studio.v1"
    ),
    "scenarios": {},
  }
  yield result["scenarios"]
  rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
  for name in (
    "INKCRE_ACCEPTANCE_AI_API_KEY",
    "INKCRE_ACCEPTANCE_OPENAI_API_KEY",
    "INKCRE_ACCEPTANCE_OPENSUBTITLES_API_KEY",
    "INKCRE_ACCEPTANCE_OPENSUBTITLES_USERNAME",
    "INKCRE_ACCEPTANCE_OPENSUBTITLES_PASSWORD",
    "INKCRE_TEST_DATABASE_URL",
  ):
    if value := os.getenv(name):
      assert json.dumps(value, ensure_ascii=False)[1:-1] not in rendered, (
        "Evidence contains an environment credential"
      )
  if output := os.getenv("INKCRE_ACCEPTANCE_VIDEO_EVIDENCE_PATH"):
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
  async_runner.run(JobManager.sync_job_types())
  keys = (
    VIDEO_RESOLVER_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_KEY,
  )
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
    providers = {"studio": provider}
    if api_key := os.getenv("INKCRE_ACCEPTANCE_OPENAI_API_KEY"):
      config = {
        "api_key": api_key,
        "reasoning_effort": os.getenv("INKCRE_ACCEPTANCE_OPENAI_REASONING_EFFORT", "high"),
      }
      if base_url := os.getenv("INKCRE_ACCEPTANCE_OPENAI_BASE_URL"):
        config["base_url"] = base_url
      providers["responses"] = AIProviderModel(
        name="L3 live video OpenAI Responses",
        dialect="core.openai-responses.v1",
        config=config,
      )
      db.add(providers["responses"])
      db.flush()

    model_groups = {}
    for role, native_id in models.items():
      provider_key = (
        "responses" if role == "chat" and "responses" in providers else "studio"
      )
      model_groups.setdefault((provider_key, native_id), []).append(role)

    rows: dict[str, AIModelModel] = {}
    model_rows = []
    for (provider_key, native_id), roles in model_groups.items():
      row = AIModelModel(
        provider=_id(providers[provider_key].id),
        native_model_id=native_id,
        capabilities=tuple(capabilities[role] for role in roles),
      )
      db.add(row)
      model_rows.append(row)
      rows.update((role, row) for role in roles)
    db.flush()
    agent = AgentDefinitionModel(
      name="L3 live video organization",
      model=_id(rows["chat"].id),
      system_prompt=(
        "You are a media interpretation Agent. Always use tools to complete the task; "
        "plain text replies alone are not saved. First, read each faithful_text_channels "
        'entry by calling the resolver tool with action="invoke" and '
        'calls=[{"block_id": <channel.block_id>, "method": "get_text_page"}]; '
        'pass each result.next_offset back as arguments={"offset": <next_offset>} '
        "for the same block until next_offset is null. Then call submit_graph once "
        "with an additive graph. "
        "Write a primary English Markdown interpretation Block (id=-1, "
        "resolver='core.markdown.v1', at least 50 words with a title, concrete "
        "observations, timestamps, concluding decisions, and source attribution). "
        "Link focal_block.id -> -1 with content='interpretation'. You may include "
        "additional Blocks (-2, -3, ...) for independently reusable entities or claims. "
        "Connect each to the graph with meaningful directed relations. Include "
        "previous_interpretation_block_id -> -1 with content='edited' when "
        "previous_interpretation_block_id is non-null. "
        "Confirm briefly only after submit_graph succeeds."
      ),
      tools=(
        RESOLVER_TOOL,
        GET_ENTITY_NEIGHBORHOOD_TOOL,
        GET_ENTITIES_TOOL,
        GET_DRAFT_GRAPH_SCHEMA_TOOL,
        DRAFT_GRAPH_TOOL,
        SUBMIT_GRAPH_TOOL,
      ),
      tool_choice="auto",
      max_model_calls_per_turn=12,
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
        MEDIA_INTERPRETATION_CONFIG_KEY,
        MEDIA_INTERPRETATION_CONFIG_SCHEMA,
        {
          "image_agent": _id(agent.id),
          "audio_agent": _id(agent.id),
          "video_agent": _id(agent.id),
        },
      )
    )
    async_runner.run(
      DeploymentConfigService.replace(
        VIDEO_RESOLVER_CONFIG_KEY,
        VIDEO_RESOLVER_CONFIG_SCHEMA,
        {
          "transcript_model": _id(rows["asr"].id),
          "text_model": _id(rows["ocr"].id),
          "subtitle_lookup": {
            "api_key": os.environ["INKCRE_ACCEPTANCE_OPENSUBTITLES_API_KEY"],
            "username": username,
            "password": password,
            "languages": ["en"],
          },
        },
      )
    )
    assert async_runner.run(MediaInterpretationBehaviorResolver.can_handle_automatic())
    yield _id(agent.id)
  finally:
    _reset_graph()
    with TestSession() as db:
      for key in keys:
        if (record := db.get(DeploymentConfigModel, key)) is not None:
          db.delete(record)
      db.delete(agent)
      db.flush()
      for row in model_rows:
        db.delete(row)
      db.flush()
      for provider_row in providers.values():
        db.delete(provider_row)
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
    content = FileMetadata(filename=title).wrap(pointer) if title else pointer
    video = await uow.blocks.create(
      BlockForm(resolver="core.video.v1", storage=-4, content=content)
    )
    edges: list[dict[str, Any]] = []
    if srt is not None:
      parent = await uow.blocks.create(
        BlockForm(resolver="core.text.v1", content="Shared attachment collection")
      )
      parent_edge = await uow.relations.create(_id(parent.id), _id(video.id), "attachment")
      edges.append(
        {"id": parent_edge.id, "from": parent.id, "to": video.id, "role": "attachment"}
      )
      for filename, data, source, role in (
        ("Captions.srt", srt, video, "subtitle"),
        (
          "Unlinked.srt",
          b"1\n00:00:00,000 --> 00:00:01,000\nUnlinked sibling caption.\n",
          parent,
          "Unlinked.srt",
        ),
      ):
        pointer = await storage.create_content(data, uow.storage)
        attachment = await uow.blocks.create(
          BlockForm(
            resolver="core.file.v1",
            storage=-4,
            content=FileMetadata(filename=filename).wrap(pointer),
          )
        )
        relation = await uow.relations.create(_id(source.id), _id(attachment.id), role)
        edges.append(
          {
            "id": relation.id,
            "from": source.id,
            "to": attachment.id,
            "role": role,
            "resolver": attachment.resolver,
            "storage": attachment.storage,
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


def _job_report(job: JobModel) -> dict[str, Any]:
  return {"id": job.id, "type": job.type, "status": job.status.value}


async def _graph(video: int) -> dict[str, list[dict[str, Any]]]:
  graph: dict[str, list[dict[str, Any]]] = {}
  async with graph_uow() as uow:
    for role in ROLES:
      rows = await uow.relations.get_outgoing_blocks(
        (video,), role, include_prefixed=role in {"subtitle", "transcript", "text"}
      )
      graph[role] = [
        {
          "edge": edge.id,
          "relation_content": edge.content,
          "from": video,
          "id": child.id,
          "resolver": child.resolver,
          "content": child.content,
        }
        for edge, child in sorted(rows, key=lambda row: _id(row[0].id))
      ]
  return graph


def _faithful(graph, role: str) -> str:
  (child,) = (child for child in graph[role] if child["resolver"] == "core.text.v1")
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
def test_embedded_subtitle_is_organized_and_recalled(async_runner, nasa, calls, run_report):
  async def scenario():
    video_path = nasa[0]
    media = _inspect(video_path)
    assert {"video", "audio", "subtitle"} <= set(media["streams"])
    video, _ = await _store(video_path)
    job = await _job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": video})
    graph = await _graph(video)
    assert "flight software" in _faithful(graph, "subtitle").casefold()
    assert not graph["transcript"] and not calls.ai["asr"]
    _successful_recognition(calls.ai["ocr"])
    if graph["text"]:
      _faithful(graph, "text")
    assert len(graph["interpretation"]) == 1, calls.chat
    (interpretation,) = graph["interpretation"]
    _markdown(interpretation, GPM_CONCEPTS)
    maintained = await LexicalRetrievalManager.maintain(materialize_missing=False)
    assert maintained.failed == 0 and maintained.unavailable == 0
    recalled = await LexicalRetrievalManager.retrieve_local("flight software")
    match_ids = [match.block.id for match in recalled.matches]
    assert {graph["subtitle"][0]["id"], interpretation["id"]} <= set(match_ids)
    run_report["embedded_subtitle"] = {
      "input": media,
      "job": _job_report(job),
      "graph": graph,
      "lexical_recall": {"query": "flight software", "block_ids": match_ids},
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_spoken_video_uses_real_asr_chunks(async_runner, nasa, calls, run_report):
  async def scenario():
    video_path = nasa[1]
    media = _inspect(video_path)
    assert sorted(media["streams"]) == ["audio", "video"]
    chunks = extract_audio_chunks(video_path.read_bytes())
    assert len(chunks) >= 2
    video, _ = await _store(video_path)
    job = await _job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": video})
    graph = await _graph(video)
    assert not graph["subtitle"]
    transcript = _faithful(graph, "transcript")
    assert sum(concept in transcript.casefold() for concept in GPM_CONCEPTS) >= 2
    assert len(TIMESTAMP.findall(transcript)) >= 2
    assert calls.ai["asr"] == ["text"] * len(chunks)
    _markdown(graph["interpretation"][0], GPM_CONCEPTS)
    run_report["spoken_asr"] = {
      "input": media,
      "job": _job_report(job),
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
def test_silent_slides_run_deduplicated_ocr(async_runner, tmp_path, calls, run_report):
  async def scenario():
    video_path = render_slides(tmp_path / "briefing.mp4")
    media = _inspect(video_path)
    assert media["streams"] == ["video"]
    video, _ = await _store(video_path)
    job = await _job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": video})
    graph = await _graph(video)
    assert not graph["subtitle"] and not graph["transcript"] and not calls.ai["asr"]
    text = _faithful(graph, "text").casefold()
    assert all(concept in text for concept in ("telemetry", "checksum", "handoff"))
    assert calls.ai["ocr"] == ["text"] * 3
    assert len(TIMESTAMP.findall(text)) == 3 < media["encoded_video_frames"]
    _markdown(
      graph["interpretation"][0], ("telemetry", "validation", "handoff", "ground station")
    )
    run_report["silent_slides"] = {
      "input": media,
      "job": _job_report(job),
      "graph": graph,
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_large_video_automatic_linked_srt_and_revision(
  async_runner, nasa, tmp_path, calls, run_report
):
  async def scenario():
    video_path, srt = nasa[2:]
    media = _inspect(video_path)
    assert media["bytes"] > 7.5 * 1024**2 > INLINE_MEDIA_MAX_BYTES
    assert media["streams"] == ["video"]
    decoy, _ = await _store(render_slides(tmp_path / "unmarked-briefing.mp4"))
    video, links = await _store(video_path, title="NASA GPM", srt=srt)
    candidate = await MediaInterpretationBehaviorResolver.record_candidate(video)
    first = await _job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    initial = await _graph(video)
    assert "flight software" in _faithful(initial, "subtitle").casefold()
    assert _faithful(initial, "subtitle") == format_timestamped_subtitles(
      parse_subtitles(srt)
    )
    raw, normalized = initial["subtitle"]
    assert raw["relation_content"] == "subtitle" and raw["resolver"] == "core.file.v1"
    linked_prefix = "subtitle:linked:v1:"
    assert normalized["relation_content"].startswith(linked_prefix)
    provenance = json.loads(normalized["relation_content"].removeprefix(linked_prefix))
    assert provenance["source_block_id"] == raw["id"]
    assert isinstance(provenance.get("source_updated_at"), str)
    assert any(edge["role"] == "Unlinked.srt" for edge in links)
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
    repeat = await _job(MEDIA_INTERPRETATION_JOB_TYPE, {})
    assert await _graph(video) == initial and calls.ai == before
    assert await _graph(decoy) == discovered and calls.chat == chat_before

    assert repeat.state["selected"] == 0
    revision = await _job(
      EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": video, "recompute": True}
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
    run_report["large_linked_srt"] = {
      "input": media,
      "attachments": links,
      "candidate": candidate.model_dump(mode="json"),
      "jobs": [_job_report(job) for job in (first, repeat, revision)],
      "automatic_replay_unchanged": True,
      "unmarked_discovery": discovered,
      "graph": updated,
      "edited": {"id": edited.id, "from": edited.from_, "to": edited.to_},
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_opensubtitles_real_download_and_personal_capture_rejection(
  async_runner, tmp_path, calls, run_report
):
  async def scenario():
    movie_path = sintel_asset()
    movie_media = _inspect(movie_path)
    assert "subtitle" not in movie_media["streams"]
    assert 880_000 <= movie_media["duration_ms"] <= 900_000
    movie, movie_links = await _store(movie_path, title="Sintel")
    movie_job = await _job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": movie})
    movie_graph = await _graph(movie)
    assert len(TIMESTAMP.findall(_faithful(movie_graph, "subtitle"))) >= 10
    assert len(movie_graph["interpretation"]) == 1, calls.chat
    (visual_samples,) = [
      call["keyframes_ms"] for call in calls.chat if call.get("video") == movie
    ]
    assert visual_samples[-1] >= movie_media["duration_ms"] * 0.8
    _markdown(movie_graph["interpretation"][0], ("sintel", "dragon", "scales", "journey"))
    (external,) = movie_graph["subtitle"]
    prefix = "subtitle:external:v1:"
    assert external["relation_content"].startswith(prefix)
    provenance = json.loads(external["relation_content"].removeprefix(prefix))
    assert provenance["provider"] == "opensubtitles"
    assert provenance["match_method"] in {"moviehash", "title_query"}
    if provenance["match_method"] == "title_query":
      assert provenance["query"] == "Sintel"
    else:
      assert provenance["moviehash"]
    assert provenance["external_file_id"] > 0
    assert provenance["subtitle_end_ms"] > 0
    assert abs(provenance["video_duration_ms"] - movie_media["duration_ms"]) < 1_000
    assert "text" in calls.ai["asr"], calls.ai["asr"]
    assert _faithful(movie_graph, "transcript")
    positive_requests = list(calls.subtitles)
    assert any(
      event.get("mode") == "moviehash" and event["status"] == 200
      for event in positive_requests
    )
    if provenance["match_method"] == "title_query":
      assert any(
        event.get("mode") == "query" and event["status"] == 200
        for event in positive_requests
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
    capture_job = await _job(EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE, {"block": capture})
    capture_graph = await _graph(capture)
    assert not capture_graph["subtitle"]
    assert "meeting checklist" in _faithful(capture_graph, "text").casefold()
    assert len(capture_graph["interpretation"]) == 1, calls.chat
    _markdown(capture_graph["interpretation"][0], ("desktop", "meeting", "checklist"))
    negative_requests = calls.subtitles[len(positive_requests) :]
    assert negative_requests
    assert all(event.get("mode") == "moviehash" for event in negative_requests)
    assert negative_requests[-1]["status"] == 200
    run_report["opensubtitles"] = {
      "movie": {
        "input": movie_media,
        "attachments": movie_links,
        "job": _job_report(movie_job),
        "graph": movie_graph,
        "requests": positive_requests,
      },
      "personal_capture": {
        "input": capture_media,
        "attachments": capture_links,
        "job": _job_report(capture_job),
        "graph": capture_graph,
        "requests": negative_requests,
      },
      "recognition": calls.ai,
      "chat": calls.chat,
    }

  async_runner.run(scenario())


@pytest.mark.usefixtures("video_agent")
def test_long_subtitle_paginated_reading(
  async_runner, tmp_path, calls, run_report, monkeypatch
):
  opening = "tidal pressure calibration"
  decision = "QUARTZ-LANTERN"
  chapters = (
    "Correct sensor drift against the reference gauge before comparing tidal readings.",
    "Log baseline pressure and reject gauges that exceed the reference tolerance.",
    "Compare readings with the tide forecast and archive the calibration table.",
  )
  captions = [
    f"Chapter {cue + 1} of tidal pressure calibration. "
    f"{chapters[cue % len(chapters)]} "
    "The team records each acceptance threshold, station ID, and calibration timestamp "
    "in a signed handoff log for the next field crew."
    for cue in range(96)
  ]
  captions.append(
    "Final decision after the field review: activate project QUARTZ-LANTERN and "
    "handoff the calibration log to the night crew. The launch authorization "
    "codeword is QUARTZ-LANTERN."
  )

  def srt_timestamp(total_seconds: int) -> str:
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},000"

  # 97 cues x 18 s (~29 min) match lecture pacing inside the 30-minute video.
  cue_seconds = 18
  srt = "\n\n".join(
    f"{index + 1}\n{srt_timestamp(index * cue_seconds)} --> "
    f"{srt_timestamp((index + 1) * cue_seconds)}\n{caption}"
    for index, caption in enumerate(captions)
  ).encode()
  faithful = format_timestamped_subtitles(parse_subtitles(srt))
  assert len(faithful) > 24_000 and faithful.index(decision) > 18_000

  async def scenario():
    path = render_slides(
      tmp_path / "lecture.mp4",
      topics=(
        ("Tidal Pressure Calibration", "Reference gauge drift baseline"),
        ("Calibration Tolerance Checks", "Station sampling and handoff log"),
        ("Field Review Summary", "Night crew operational handoff"),
      ),
      seconds_per_slide=600,
      rate=1,
      gop_size=60,
    )
    media = _inspect(path)
    assert media["duration_ms"] >= len(captions) * cue_seconds * 1000
    video, _ = await _store(path, title="Tidal pressure calibration lecture", srt=srt)
    await MediaInterpretationBehaviorResolver.interpret_local(video)
    initial = next(event for event in calls.chat if event.get("video") == video)
    channel = next(item for item in initial["channels"] if item["role"] == "subtitle")
    assert channel["total_chars"] > 24_000 and "preview" not in channel
    tool_sequence = [
      tool_name for event in calls.chat for tool_name in event.get("tool_calls", [])
    ]
    assert RESOLVER_TOOL in tool_sequence
    page_offsets = {
      offset
      for event in calls.chat
      for block_id, offset in event.get("text_page_calls", [])
      if block_id == channel["block_id"]
    }
    assert 0 in page_offsets and max(page_offsets) >= 24_000
    graph = await _graph(video)
    (interpretation,) = graph["interpretation"]
    assert interpretation["resolver"] == "core.markdown.v1"
    content = interpretation["content"].casefold()
    assert opening in content and decision.casefold() in content
    assert sum(event.get("submit_graph_calls", 0) for event in calls.chat) >= 1
    run_report["long_subtitle_paginated_reading"] = {
      "channel": channel,
      "tool_sequence": tool_sequence,
      "graph": graph,
      "chat": calls.chat,
    }

  async_runner.run(scenario())
