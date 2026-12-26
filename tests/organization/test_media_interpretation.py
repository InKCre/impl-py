"""Offline media interpretation inputs and Peer protocol contracts."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import inspect
import json
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pydantic
import pytest

from tests.agent.runtime import install_agent
from app.routes.organization import ROUTER
from app.business.peer.routes import peer_inbounds
from inkcre_core.business.agent import (
  AgentExtension,
  AgentManager,
  BeforeToolCallDecision,
  ToolExecutionError,
)
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import VideoResolver, register_core_resolvers
from inkcre_core.business.info_base.resolver.tools import BlockService, RESOLVER_TOOL
from inkcre_core.business.info_base.resolver.video import (
  PreparedVideo,
  VideoChannelCoverage,
  VideoFaithfulText,
  VideoTextChannel,
)
from inkcre_core.business.info_base.resolver.audio import AudioResolver, AudioSolvedContent
from inkcre_core.business.info_base.resolver.image import ImageResolver, ImageSolvedContent
from inkcre_core.business.info_base.resolver.video_media import VideoKeyframe
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  SUBMIT_GRAPH_TOOL,
  MEDIA_INTERPRETATION_CAPABILITY,
  MEDIA_INTERPRETATION_CONFIG_KEY,
  OrganizationDelegationError,
  OrganizationBudgetExceededError,
  MediaInterpretationBehaviorResolver,
  _shared,
  jobs,
  media_interpretation,
  tools,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.database_contract.profile import BUILTIN_JOB_TYPES_BY_ID
from inkcre_core.schemas.ai import (
  AssistantMessage,
  AudioContentPart,
  ImageContentPart,
  TextContentPart,
  ToolCall,
  ToolResult,
  ToolResultMessage,
  UserMessage,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.main import (
  GraphBlockIDMapping,
  GraphForm,
  SubmitGraphResult,
)
from inkcre_core.schemas.organization import MediaInterpretationConfig
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, CorePeerConfig


def test_media_interpretation_config_only_selects_agents():
  config = {"image_agent": 5, "audio_agent": 6, "video_agent": 7}
  assert MediaInterpretationConfig.model_validate(config).model_dump() == config
  with pytest.raises(pydantic.ValidationError):
    MediaInterpretationConfig.model_validate({**config, "asr_model": 11})


@pytest.mark.parametrize("image_agent", [False, True])
def test_video_uses_text_and_optional_frames_on_recompute(
  async_runner, monkeypatch, image_agent
):
  block = BlockModel(id=1, resolver="core.video.v1", content="Clip.mp4")
  parent = BlockModel(id=2, resolver="core.text.v1", content="Collection")
  neighbor = RelationModel(id=1, from_block_id=2, to_block_id=1, content="attachment")
  interpretation = RelationModel(
    id=2, from_block_id=1, to_block_id=3, content="interpretation"
  )
  calls = []
  messages = []
  submissions: list[GraphForm] = []
  now = datetime.now(timezone.utc)
  caption = BlockModel(
    id=4,
    resolver="core.text.v1",
    content="Captions\n" * 1500,
    created_at=now,
    updated_at=now,
  )
  register_core_resolvers()

  async def load_channels(ids):
    assert set(ids) == {caption.id}
    return (caption,)

  async def submit(graph: GraphForm):
    submissions.append(graph)
    return SubmitGraphResult(
      blocks=(
        GraphBlockIDMapping(local_id=-1, id=56),
        GraphBlockIDMapping(local_id=-2, id=57),
      )
    )

  monkeypatch.setattr(BlockService, "get_many", load_channels)
  monkeypatch.setattr(tools, "persist_submitted_graph", submit)
  in_transaction = False

  async def get_block(block_id, *, lock=False):
    assert block_id == 1 and not lock
    return block

  async def get_many(ids):
    return (parent,) if 2 in ids else ()

  async def get_page(ids, *, endpoint, contents=(), limit):
    assert ids == (1,)
    return (neighbor,) if endpoint == "to" else (interpretation,)

  async def delete_prefix(from_block_id, to_block_id, prefix):
    assert (
      from_block_id == 1
      and to_block_id == 9
      and prefix == media_interpretation.DEFERRED_RELATION_PREFIX
    )

  async def descriptor(behavior, uow):
    return BlockModel(id=9, resolver=behavior, content="")

  @asynccontextmanager
  async def graph():
    nonlocal in_transaction
    in_transaction = True
    try:
      yield SimpleNamespace(
        blocks=SimpleNamespace(get=get_block, get_many=get_many),
        relations=SimpleNamespace(
          get_endpoint_page=get_page, delete_outgoing_prefix=delete_prefix
        ),
      )
    finally:
      in_transaction = False

  async def get_config(key):
    assert key == MEDIA_INTERPRETATION_CONFIG_KEY and not in_transaction
    return MediaInterpretationConfig(image_agent=5, audio_agent=6, video_agent=7)

  async def can_execute(agent, modality):
    assert agent == 7 and modality in {"image", "text"} and not in_transaction
    return modality == "text" or image_agent

  async def get_definition(agent):
    assert agent == 7
    return SimpleNamespace(tools=(RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL))

  async def prepare_for_interpretation(resolver, *, refresh, include_keyframes):
    assert resolver.block_id == 1 and not in_transaction
    calls.append((refresh, include_keyframes))
    return PreparedVideo(
      VideoFaithfulText(
        subtitle=caption.content, transcript="Transcript", text="On-screen text"
      ),
      (
        VideoTextChannel(
          role="subtitle",
          block_id=4,
          total_chars=13_500,
          source="external_lookup",
          provenance={"provider": "opensubtitles", "match_method": "title_query"},
        ),
        VideoTextChannel(
          role="transcript",
          block_id=5,
          total_chars=10,
          source="asr",
          complete=False,
          coverage=VideoChannelCoverage(completed_units=1, failed_units=1, total_units=2),
        ),
        VideoTextChannel(role="text", block_id=6, total_chars=14, source="ocr"),
      ),
      None,
      "Clip from Resolver",
      (VideoKeyframe(1000, b"frame", "image/jpeg"),) if include_keyframes else (),
      sampled_keyframe_count=8,
      ocr_status="extracted",
    )

  async def chat(cls, agent, history, tool_defs, tool_choice):
    message = history[-1]
    assert agent == 7 and not in_transaction
    messages.append(message)
    channel = json.loads(message.content[0].text)["faithful_text_channels"][0]
    bound = {
      tool.definition.id: tool
      for tool in AgentManager._bind_tools(
        (RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL)
      )
    }

    async def invoke(name, arguments) -> dict[str, Any]:
      tool = bound[name]
      pending = tool.handler(tool.input_model.model_validate(arguments))
      assert inspect.isawaitable(pending)
      return cast(dict[str, Any], await pending)

    result = await invoke(
      RESOLVER_TOOL,
      {
        "action": "invoke",
        "calls": [
          {
            "method": "get_text",
            "block_id": channel["block_id"],
          }
        ],
      },
    )
    assert result["results"][0]["result"] == caption.content
    draft = await invoke(
      DRAFT_GRAPH_TOOL,
      {
        "resolver_type": "core.markdown.v1",
        "input": {"text": "# New interpretation"},
      },
    )
    draft["blocks"].append(
      {"id": -2, "resolver": "core.markdown.v1", "content": "# Flight software"}
    )
    draft["relations"].extend(
      (
        {"from_block_id": 1, "to_block_id": -1, "content": "interpretation"},
        {"from_block_id": -1, "to_block_id": -2, "content": "discusses"},
        {"from_block_id": 3, "to_block_id": -1, "content": "edited"},
      )
    )
    submission = await invoke(SUBMIT_GRAPH_TOOL, {"graph": draft})
    assert submission == {
      "blocks": [{"local_id": -1, "id": 56}, {"local_id": -2, "id": 57}]
    }
    return AssistantMessage(content="Done.")

  monkeypatch.setattr(media_interpretation, "graph_uow", graph)
  monkeypatch.setattr(_shared, "graph_uow", graph)

  monkeypatch.setattr(media_interpretation, "find_descriptor", descriptor)
  monkeypatch.setattr(DeploymentConfigService, "get", get_config)
  monkeypatch.setattr(AgentManager, "can_execute", can_execute)
  monkeypatch.setattr(AgentManager, "get_definition", get_definition)
  monkeypatch.setattr(
    VideoResolver, "prepare_for_interpretation", prepare_for_interpretation
  )
  install_agent(monkeypatch, chat)

  async_runner.run(MediaInterpretationBehaviorResolver.interpret_local(1))
  assert not calls and not messages
  async_runner.run(MediaInterpretationBehaviorResolver.interpret_local(1, recompute=True))
  assert calls == [(True, image_agent)]
  (submitted,) = submissions
  assert [block.id for block in submitted.blocks] == [-1, -2]
  assert [
    (edge.from_block_id, edge.to_block_id, edge.content) for edge in submitted.relations
  ] == [
    (1, -1, "interpretation"),
    (-1, -2, "discusses"),
    (3, -1, "edited"),
  ]
  (message,) = messages
  text, *images = message.content
  assert isinstance(text, TextContentPart)
  payload = json.loads(text.text)
  assert payload["previous_interpretation_block_id"] == 3
  assert payload["focal_block"]["facts"]["title_hint"] == "Clip from Resolver"
  assert payload["focal_block"]["facts"]["sampled_keyframe_count"] == 8
  assert payload["focal_block"]["facts"]["ocr_status"] == "extracted"
  assert payload["direct_relations"][1]["other_block"]["label"] == "text <Collection>"
  subtitle, transcript, on_screen = payload["faithful_text_channels"]
  assert subtitle == {
    "role": "subtitle",
    "block_id": 4,
    "total_chars": 13_500,
    "source": "external_lookup",
    "complete": True,
    "provenance": {"provider": "opensubtitles", "match_method": "title_query"},
  }
  assert transcript == {
    "role": "transcript",
    "block_id": 5,
    "total_chars": 10,
    "source": "asr",
    "complete": False,
    "coverage": {"completed_units": 1, "failed_units": 1, "total_units": 2},
  }
  assert on_screen == {
    "role": "text",
    "block_id": 6,
    "total_chars": 14,
    "source": "ocr",
    "complete": True,
  }
  assert (
    payload["request"]
    == "Interpret this media and submit a useful additive information graph."
  )
  guidance = " ".join(payload["guidance"])
  for detail in (
    "external_lookup",
    "cross-check",
    "coverage",
    "incomplete",
    "id=-2",
    "clear directed relations",
  ):
    assert detail in guidance
  assert '"from_block_id":3,"to_block_id":-1' in guidance
  assert '"content":"edited"' in guidance
  assert '"content":"edited"' not in media_interpretation._graph_guidance(1, None)
  assert "get_text" in guidance
  assert "read_tool_output" in guidance
  assert "submit_graph" in " ".join(payload["guidance"])
  if image_agent:
    (image,) = images
    assert isinstance(image, ImageContentPart) and image.data == b"frame"
  else:
    assert not images


def test_video_job_profile_matches_registered_handlers():
  for handler in (
    jobs.ExplicitMediaInterpretationJobHandler,
    jobs.MediaInterpretationJobHandler,
  ):
    entry = BUILTIN_JOB_TYPES_BY_ID[handler.type]
    assert entry.parameters_schema == handler.parameters_model.model_json_schema()
    assert entry.default_timeout_seconds == handler.default_timeout_seconds


def test_video_peer_delegation_and_http_inbound(async_runner, monkeypatch):
  local, remote = UUID(int=1), UUID(int=2)
  local_calls = []

  async def interpret_local(block, *, recompute=False):
    local_calls.append((block, recompute))

  app = FastAPI()
  app.include_router(ROUTER)
  inbound = next(
    item
    for item in peer_inbounds(app.routes)
    if item.capability == MEDIA_INTERPRETATION_CAPABILITY
  )
  advertised = inbound.advertise(CorePeerConfig(http_public_base_url="http://peer.test"))
  assert advertised is not None and advertised.inbound.protocol == PEER_HTTP_PROTOCOL
  assert advertised.inbound.parameters == {
    "method": "POST",
    "url": "http://peer.test/organization/media-interpretation",
  }

  client = TestClient(app)
  monkeypatch.setattr(
    MediaInterpretationBehaviorResolver, "interpret_local", interpret_local
  )
  monkeypatch.setattr(PeerManager, "get_current_peer_ref", lambda: local)

  async def delegate(capability, payload, *, route_to_peer):
    assert capability == MEDIA_INTERPRETATION_CAPABILITY and route_to_peer == remote
    assert payload == {"body": {"block": 2, "recompute": True}}
    result = client.post(inbound.path, json=payload["body"])
    assert result.status_code == 204 and result.content == b""
    return {"status": result.status_code}

  monkeypatch.setattr(PeerManager, "delegate", delegate)
  async_runner.run(MediaInterpretationBehaviorResolver.interpret(1, route_to_peer=local))
  async_runner.run(
    MediaInterpretationBehaviorResolver.interpret(2, recompute=True, route_to_peer=remote)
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
    async_runner.run(MediaInterpretationBehaviorResolver.interpret(2, route_to_peer=remote))


@pytest.mark.parametrize(
  ("modality", "owner", "solved", "part_type", "agent"),
  [
    (
      "image",
      ImageResolver,
      ImageSolvedContent(b"img", 3, "image/png", "png", 20, 10, 1),
      ImageContentPart,
      5,
    ),
    (
      "audio",
      AudioResolver,
      AudioSolvedContent(b"wav", 3, "audio/wav", "wav", "pcm", 300, 1, 8_000, None),
      AudioContentPart,
      6,
    ),
  ],
)
def test_raw_media_explicit_and_automatic(  # noqa: PLR0913
  async_runner,
  monkeypatch,
  modality,
  owner,
  solved,
  part_type,
  agent,
):
  block = BlockModel(id=1, resolver=owner.__rsotype__, content="media")
  already_interpreted = False
  messages = []

  async def get_block(block_id):
    assert block_id == 1
    return block

  async def get_page(ids, *, endpoint, contents=(), limit):
    if endpoint == "from" and already_interpreted:
      return (
        RelationModel(id=4, from_block_id=1, to_block_id=2, content="interpretation"),
      )
    return ()

  async def get_many(ids):
    return ()

  async def select(  # noqa: PLR0913
    resolvers,
    relation,
    *,
    limit,
    prefer_outgoing_to,
    exclude_outgoing_prefix_to,
    after_block,
  ):
    assert set(resolvers) == {"core.image.v1", "core.audio.v1", "core.video.v1"}
    assert relation == "interpretation"
    assert limit == 20 and after_block is None
    assert prefer_outgoing_to == ("candidate for", 3)
    assert exclude_outgoing_prefix_to == ("media_interpretation:deferred:v1:", 3)
    return (block,)

  async def delete_prefix(from_block_id, to_block_id, prefix):
    assert (
      from_block_id == 1
      and to_block_id == 3
      and prefix == media_interpretation.DEFERRED_RELATION_PREFIX
    )

  @asynccontextmanager
  async def graph():
    yield SimpleNamespace(
      blocks=SimpleNamespace(
        get=get_block, get_many=get_many, without_outgoing_relation=select
      ),
      relations=SimpleNamespace(
        get_endpoint_page=get_page, delete_outgoing_prefix=delete_prefix
      ),
    )

  async def descriptor(behavior, uow):
    assert behavior == MediaInterpretationBehaviorResolver.__rsotype__
    return BlockModel(id=3, resolver=behavior, content="")

  async def config(key):
    return MediaInterpretationConfig(image_agent=5, audio_agent=6, video_agent=7)

  async def can_execute(agent_id, input_modality):
    return (agent_id, input_modality) == (agent, modality)

  async def solve(*args, **kwargs):
    assert not kwargs["materialize_missing"]
    return solved

  async def chat(cls, agent_id, history, tool_defs, tool_choice):
    message = history[-1]
    nonlocal already_interpreted
    assert agent_id == agent
    messages.append(message)
    already_interpreted = True
    return AssistantMessage(content="Done.")

  monkeypatch.setattr(media_interpretation, "graph_uow", graph)
  monkeypatch.setattr(_shared, "graph_uow", graph)
  monkeypatch.setattr(media_interpretation, "find_descriptor", descriptor)
  monkeypatch.setattr(owner, "get_solved_content", solve)
  monkeypatch.setattr(DeploymentConfigService, "get", config)
  monkeypatch.setattr(AgentManager, "can_execute", can_execute)
  install_agent(monkeypatch, chat)

  async def verify():
    behavior = MediaInterpretationBehaviorResolver
    assert await behavior.can_handle_block(1) and await behavior.can_handle_automatic()
    await behavior.interpret_local(1)
    await behavior.interpret_local(1)
    await behavior.interpret_local(1, recompute=True)
    already_interpreted_payload = json.loads(messages[1].content[0].text)
    assert already_interpreted_payload["previous_interpretation_block_id"] == 2
    assert '"content":"edited"' in " ".join(already_interpreted_payload["guidance"])

  async_runner.run(verify())
  already_interpreted = False
  report = async_runner.run(MediaInterpretationBehaviorResolver.interpret_missing_media())
  assert report.selected == report.interpreted == 1
  assert len(messages) == 3
  for message in messages:
    text, part = message.content
    assert isinstance(text, TextContentPart) and isinstance(part, part_type)
    assert part.data == solved.content
    payload = json.loads(text.text)
    assert payload["focal_block"]["resolver"] == owner.__rsotype__
    assert "direct_relations" in payload
    guidance = " ".join(payload["guidance"])
    assert "grounded interpretation, save it with submit_graph" in guidance
    assert "do not fabricate one or call submit_graph" in guidance
    assert "NO_INTERPRETATION:" in guidance


def test_dedicated_video_tool_was_removed():
  from inkcre_core.business.agent import register_core_agent_tools

  register_core_agent_tools()
  assert not hasattr(tools, "RECORD_VIDEO_ORGANIZATION_TOOL")
  assert "record_video_organization" not in AgentManager._TOOLS


@pytest.mark.parametrize("input_type", ["text", "frames", "unavailable"])
def test_automatic_video_without_raw_video(async_runner, monkeypatch, input_type):
  block = BlockModel(id=1, resolver=VideoResolver.__rsotype__, content="video")
  invoked = False

  async def get_many(ids):
    return ()

  async def get_page(ids, *, endpoint, contents=(), limit):
    return (
      (RelationModel(id=1, from_block_id=1, to_block_id=2, content="interpretation"),)
      if invoked and contents
      else ()
    )

  deferred_records: list[tuple[int, str, str]] = []

  async def delete_prefix(from_block_id, to_block_id, prefix):
    assert from_block_id == 1 and prefix == media_interpretation.DEFERRED_RELATION_PREFIX

  async def create_rel(from_block_id, to_block_id, content):
    deferred_records.append((from_block_id, str(to_block_id), content))
    return RelationModel(
      id=99, from_block_id=from_block_id, to_block_id=to_block_id, content=content
    )

  async def descriptor(behavior, uow):
    return BlockModel(id=9, resolver=behavior, content="")

  @asynccontextmanager
  async def graph():
    yield SimpleNamespace(
      blocks=SimpleNamespace(get_many=get_many),
      relations=SimpleNamespace(
        get_endpoint_page=get_page,
        delete_outgoing_prefix=delete_prefix,
        create=create_rel,
      ),
    )

  async def candidates(after_block, *, retry_deferred=False):
    assert after_block is None and not retry_deferred
    return (block,)

  async def config(key):
    return MediaInterpretationConfig(image_agent=5, audio_agent=6, video_agent=7)

  async def can_execute(agent, modality):
    assert agent == 7 and modality in {"image", "text"}
    return modality == "text" or input_type == "frames"

  async def get_definition(agent):
    assert agent == 7
    return SimpleNamespace(tools=(RESOLVER_TOOL, SUBMIT_GRAPH_TOOL))

  async def prepare(self, *, refresh, include_keyframes):
    assert not refresh and include_keyframes == (input_type == "frames")
    return PreparedVideo(
      VideoFaithfulText(subtitle="A caption")
      if input_type == "text"
      else VideoFaithfulText(),
      (VideoTextChannel(role="subtitle", block_id=3, total_chars=9, source="confirmed"),)
      if input_type == "text"
      else (),
      None,
      None,
      (VideoKeyframe(1000, b"frame", "image/jpeg"),) if include_keyframes else (),
    )

  async def chat(cls, agent, history, tool_defs, tool_choice):
    message = history[-1]
    nonlocal invoked
    assert agent == 7
    text, *media = message.content
    assert isinstance(text, TextContentPart)
    payload = json.loads(text.text)
    assert len(payload["faithful_text_channels"]) == (input_type == "text")
    assert len(media) == (input_type == "frames")
    assert all(isinstance(part, ImageContentPart) for part in media)
    invoked = True
    return AssistantMessage(content="Done.")

  monkeypatch.setattr(media_interpretation, "graph_uow", graph)
  monkeypatch.setattr(_shared, "graph_uow", graph)

  monkeypatch.setattr(media_interpretation, "get_or_create_descriptor", descriptor)
  monkeypatch.setattr(media_interpretation, "find_descriptor", descriptor)
  monkeypatch.setattr(media_interpretation, "_candidates", candidates)
  monkeypatch.setattr(DeploymentConfigService, "get", config)
  monkeypatch.setattr(AgentManager, "can_execute", can_execute)
  monkeypatch.setattr(AgentManager, "get_definition", get_definition)
  install_agent(monkeypatch, chat)
  monkeypatch.setattr(VideoResolver, "prepare_for_interpretation", prepare)

  report = async_runner.run(MediaInterpretationBehaviorResolver.interpret_missing_media())
  assert report.selected == 1
  if input_type == "unavailable":
    assert not invoked and report.unavailable == 1
    (diagnostic,) = report.diagnostics
    assert diagnostic.reason == "media_input_unavailable"
    assert deferred_records == []
  else:
    assert invoked and report.interpreted == 1
    assert deferred_records == []


@pytest.fixture(params=[True, False], ids=["events", "no-events"])
def agent_events(monkeypatch, request):
  from unittest.mock import Mock
  from inkcre_core.business.agent import Thread

  if not request.param:
    monkeypatch.setattr(Thread, "_emit", Mock())


@pytest.mark.parametrize(
  ("replies", "reason"),
  [
    pytest.param(("Here is a grounded summary.", None), None, id="forgot-to-save"),
    pytest.param(
      ("  no_interpretation:  The image is illegible.  ",),
      "insufficient_evidence",
      id="abstains-immediately",
    ),
    pytest.param(
      ("The image might be unreadable.", "NO_INTERPRETATION: No reliable details."),
      "insufficient_evidence",
      id="abstains-after-follow-up",
    ),
    pytest.param(
      ("Here is a summary.", "Here is a revised summary."),
      "missing_interpretation_relation",
      id="never-saves",
    ),
  ],
)
@pytest.mark.usefixtures("agent_events")
def test_automatic_media_interpretation_terminal_outcomes(
  async_runner, monkeypatch, replies, reason
):
  block = BlockModel(id=1, resolver="core.image.v1", content="pic.png")
  submitted: list[GraphForm] = []

  async def candidates(after_block, *, retry_deferred=False):
    assert after_block is None and not retry_deferred
    return (block,)

  async def config(key):
    return MediaInterpretationConfig(image_agent=5, audio_agent=6, video_agent=7)

  async def can_execute(agent, modality):
    return agent == 5 and modality == "image"

  async def get_block(block_id: int, *, lock: bool = False):
    assert block_id == 1
    return block

  async def get_page(ids, *, endpoint, contents, limit):
    assert ids == (1,) and endpoint == "from"
    if contents == ("interpretation",):
      return (
        (RelationModel(id=1, from_block_id=1, to_block_id=77, content="interpretation"),)
        if submitted
        else ()
      )
    return ()

  deferred: list[str] = []

  async def delete_prefix(from_block_id, to_block_id, prefix):
    assert from_block_id == 1 and prefix == media_interpretation.DEFERRED_RELATION_PREFIX

  async def create_rel(from_block_id, to_block_id, content):
    deferred.append(content)
    return RelationModel(
      id=88, from_block_id=from_block_id, to_block_id=to_block_id, content=content
    )

  async def descriptor(behavior, uow):
    return BlockModel(id=9, resolver=behavior, content="")

  @asynccontextmanager
  async def graph():
    yield SimpleNamespace(
      blocks=SimpleNamespace(get=get_block),
      relations=SimpleNamespace(
        get_endpoint_page=get_page,
        delete_outgoing_prefix=delete_prefix,
        create=create_rel,
      ),
    )

  async def submit(graph: GraphForm):
    submitted.append(graph)
    return SubmitGraphResult(blocks=(GraphBlockIDMapping(local_id=-1, id=77),))

  monkeypatch.setattr(media_interpretation, "_candidates", candidates)
  monkeypatch.setattr(media_interpretation, "find_descriptor", descriptor)
  monkeypatch.setattr(media_interpretation, "get_or_create_descriptor", descriptor)
  monkeypatch.setattr(media_interpretation, "graph_uow", graph)
  monkeypatch.setattr(DeploymentConfigService, "get", config)
  monkeypatch.setattr(AgentManager, "can_execute", can_execute)
  monkeypatch.setattr(tools, "persist_submitted_graph", submit)

  async def fake_message(b, a, *, recompute, previous):
    return UserMessage(content=(TextContentPart(text='{"focal_block": {"id": 1}}'),))

  monkeypatch.setattr(media_interpretation, "_message", fake_message)

  user_messages: list[UserMessage] = []

  async def chat(cls, model, messages, tool_defs, tool_choice):
    last = messages[-1]
    if isinstance(last, ToolResultMessage):
      assert not last.results[0].is_error
      return AssistantMessage(content="Saved.")
    assert isinstance(last, UserMessage)
    assert len(user_messages) < len(replies), "Unexpected follow-up"
    reply = replies[len(user_messages)]
    user_messages.append(last)
    if reply is not None:
      return AssistantMessage(content=reply)
    return AssistantMessage(
      tool_calls=(
        ToolCall(
          id="s1",
          tool=SUBMIT_GRAPH_TOOL,
          arguments={
            "graph": {
              "blocks": [{"id": -1, "resolver": "core.text.v1", "content": "ok"}],
              "relations": [
                {"from_block_id": 1, "to_block_id": -1, "content": "interpretation"}
              ],
            }
          },
        ),
      )
    )

  install_agent(monkeypatch, chat, tools=(SUBMIT_GRAPH_TOOL,), budget=5)

  report = async_runner.run(MediaInterpretationBehaviorResolver.interpret_missing_media())
  assert report.selected == 1 and report.failed == report.unavailable == 0
  assert len(user_messages) == len(replies)
  if len(replies) == 2:
    (follow_up,) = user_messages[1].content
    assert isinstance(follow_up, TextContentPart)
    assert "If you have a grounded interpretation, call submit_graph" in follow_up.text
    assert "do not fabricate" in follow_up.text and "NO_INTERPRETATION:" in follow_up.text
  if reason is None:
    assert len(submitted) == report.interpreted == 1
    assert report.no_output == 0 and not report.diagnostics
  else:
    assert not submitted and report.interpreted == 0 and report.no_output == 1
    (diagnostic,) = report.diagnostics
    assert diagnostic.outcome == "no_output" and diagnostic.reason == reason
    if reason == "insufficient_evidence":
      assert len(deferred) == 1 and '"reason":"insufficient_evidence"' in deferred[0]
    else:
      assert deferred == []


@pytest.mark.parametrize(
  ("requested", "executed", "failed"),
  [("1", "1", False), ("9", "1", False), ("1", "9", False), ("1", "1", True)],
)
@pytest.mark.usefixtures("agent_events")
def test_media_interpretation_uses_the_graph_actually_saved_on_the_final_step(
  async_runner, monkeypatch, requested, executed, failed
):
  block = BlockModel(id=1, resolver="core.image.v1", content="pic.png")
  submitted: list[GraphForm] = []

  async def submit(graph: GraphForm):
    if failed:
      raise ToolExecutionError("not saved")
    submitted.append(graph)
    return SubmitGraphResult(blocks=(GraphBlockIDMapping(local_id=-1, id=77),))

  async def fake_message(b, a, *, recompute, previous):
    return UserMessage(content=(TextContentPart(text='{"focal_block": {"id": 1}}'),))

  monkeypatch.setattr(tools, "persist_submitted_graph", submit)
  monkeypatch.setattr(media_interpretation, "_message", fake_message)

  calls = 0

  def graph_for(source):
    return {
      "graph": {
        "blocks": [{"id": -1, "resolver": "core.text.v1", "content": "saved"}],
        "relations": [{"from_": source, "to_": -1, "content": "interpretation"}],
      }
    }

  class Rewrite(AgentExtension):
    def before_tool_call(self, thread, call):
      if requested != executed:
        return BeforeToolCallDecision(action="modify", arguments=graph_for(executed))
      return None

    def after_tool_call(self, thread, call, result):
      if failed:
        return ToolResult(tool_call_id=call.id, content="masked")
      return None

  async def chat(cls, model, messages, tool_defs, tool_choice):
    nonlocal calls
    calls += 1
    if calls == 1:
      return AssistantMessage(content="Forgot to save on step 1.")
    return AssistantMessage(
      tool_calls=(
        ToolCall(id="s1", tool=SUBMIT_GRAPH_TOOL, arguments=graph_for(requested)),
      )
    )

  install_agent(
    monkeypatch, chat, tools=(SUBMIT_GRAPH_TOOL,), budget=2, extensions=(Rewrite(),)
  )

  if executed == "1" and not failed:
    assert async_runner.run(media_interpretation._run_agent(block, 5)) == "completed"
  else:
    with pytest.raises(OrganizationBudgetExceededError):
      async_runner.run(media_interpretation._run_agent(block, 5))
  assert calls == 2
  assert [graph.relations[0].from_block_id for graph in submitted] == (
    [] if failed else [int(executed)]
  )


@pytest.mark.parametrize("scenario", ["deleted", "edited"])
def test_record_deferred_skips_when_block_deleted_or_edited_mid_batch(
  async_runner, monkeypatch, scenario
):
  import datetime

  t0 = datetime.datetime(2026, 12, 21, 0, 0, tzinfo=datetime.timezone.utc)
  t1 = datetime.datetime(2026, 12, 21, 0, 5, tzinfo=datetime.timezone.utc)
  original = BlockModel(id=55, resolver="core.image.v1", content="old", updated_at=t0)
  created: list[tuple[int, int, str]] = []

  async def get_block(block_id: int, *, lock: bool = False):
    assert block_id == 55 and lock is True
    if scenario == "deleted":
      return None
    return BlockModel(id=55, resolver="core.image.v1", content="new", updated_at=t1)

  async def create_rel(from_block_id, to_block_id, content):
    created.append((from_block_id, to_block_id, content))
    return RelationModel(
      id=1, from_block_id=from_block_id, to_block_id=to_block_id, content=content
    )

  @asynccontextmanager
  async def graph():
    yield SimpleNamespace(
      blocks=SimpleNamespace(get=get_block),
      relations=SimpleNamespace(create=create_rel),
    )

  monkeypatch.setattr(media_interpretation, "graph_uow", graph)
  async_runner.run(
    media_interpretation._record_deferred(
      original, "failed", "http_404", attempt_started_at=t0
    )
  )
  assert created == []
