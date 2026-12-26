"""Offline media interpretation inputs and Peer protocol contracts."""

from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pydantic
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.business.peer.routes import peer_inbounds
from app.routes.organization import ROUTER
from inkcre_core.business.agent import (
  AgentExtension,
  BeforeToolCallDecision,
  ToolExecutionError,
)
from inkcre_core.business.organization import (
  MEDIA_INTERPRETATION_CAPABILITY,
  SUBMIT_GRAPH_TOOL,
  MediaInterpretationBehaviorResolver,
  OrganizationBudgetExceededError,
  OrganizationDelegationError,
  media_interpretation,
  tools,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.ai import (
  AssistantMessage,
  TextContentPart,
  ToolCall,
  ToolResult,
  UserMessage,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.main import (
  GraphBlockIDMapping,
  GraphForm,
  SubmitGraphResult,
)
from inkcre_core.schemas.organization import MediaInterpretationConfig
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, CorePeerConfig
from tests.agent.runtime import install_agent


def test_media_interpretation_config_only_selects_agents():
  config = {"image_agent": 5, "audio_agent": 6, "video_agent": 7}
  assert MediaInterpretationConfig.model_validate(config).model_dump() == config
  with pytest.raises(pydantic.ValidationError):
    MediaInterpretationConfig.model_validate({**config, "asr_model": 11})


async def test_video_peer_delegation_and_http_inbound(monkeypatch):
  local, remote = UUID(int=1), UUID(int=2)
  interpret_local = AsyncMock()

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
  await MediaInterpretationBehaviorResolver.interpret(1, route_to_peer=local)
  await MediaInterpretationBehaviorResolver.interpret(
    2, recompute=True, route_to_peer=remote
  )
  assert interpret_local.await_args_list == [
    call(1, recompute=False),
    call(2, recompute=True),
  ]
  assert (
    client.post(inbound.path, json={"block": 3, "route_to_peer": str(remote)}).status_code
    == 422
  )

  monkeypatch.setattr(
    PeerManager, "delegate", AsyncMock(return_value={"status": 204, "body": None})
  )
  with pytest.raises(OrganizationDelegationError):
    await MediaInterpretationBehaviorResolver.interpret(2, route_to_peer=remote)


@pytest.fixture(params=[True, False], ids=["events", "no-events"])
def agent_events(monkeypatch, request):
  from inkcre_core.business.agent import Thread

  if not request.param:
    monkeypatch.setattr(Thread, "_emit", Mock())


@pytest.mark.parametrize(
  ("requested", "executed", "failed"),
  [("1", "1", False), ("9", "1", False), ("1", "9", False), ("1", "1", True)],
)
@pytest.mark.usefixtures("agent_events")
async def test_media_interpretation_uses_the_graph_actually_saved_on_the_final_step(
  monkeypatch, requested, executed, failed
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

  call = ToolCall(id="s1", tool=SUBMIT_GRAPH_TOOL, arguments=graph_for(requested))
  chat = AsyncMock(
    side_effect=[
      AssistantMessage(content="Forgot to save on step 1."),
      AssistantMessage(tool_calls=(call,)),
    ]
  )
  install_agent(
    monkeypatch, chat, tools=(SUBMIT_GRAPH_TOOL,), budget=2, extensions=(Rewrite(),)
  )

  if executed == "1" and not failed:
    assert await media_interpretation._run_agent(block, 5) == "completed"
  else:
    with pytest.raises(OrganizationBudgetExceededError):
      await media_interpretation._run_agent(block, 5)
  assert [graph.relations[0].from_block_id for graph in submitted] == (
    [] if failed else [int(executed)]
  )
