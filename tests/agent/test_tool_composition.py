"""Agent Tool visibility follows the SDK and service composition boundaries."""

import subprocess
import sys


def test_tool_catalog_and_service_registration_in_fresh_process():
  probe = """
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pydantic

from app.business.sink.agent_query import register_agent_query_tool
from app.routes.agent import ROUTER
from inkcre_core.business.agent import (
  AgentManager,
  DuplicateAgentToolRegistrationError,
  register_core_agent_tools,
)

app = FastAPI()
app.include_router(ROUTER)
with TestClient(app) as client:
  # Importing Sink and route modules must not register the delivery Tool.
  before = {row["id"] for row in client.get("/agent-tools").json()["tools"]}
  assert {"retrieve", "resolver", "find_path", "draft_graph"} <= before
  assert client.get("/agent-tools/submit_query_result").status_code == 404

  register_core_agent_tools()  # Compatibility call may occur after the first SDK lookup.
  register_agent_query_tool()
  register_agent_query_tool()

  class Input(pydantic.BaseModel):
    value: int

  def custom(input: Input):
    return input.value

  register = AgentManager.tool("extension.test", description="Extension probe")
  assert register(custom) is custom
  assert register(custom) is custom
  try:
    AgentManager.tool("retrieve", description="Conflicting Tool")(custom)
  except DuplicateAgentToolRegistrationError:
    pass
  else:
    raise AssertionError("custom registration replaced a built-in Tool")

  response = client.get("/agent-tools")
  assert response.status_code == 200
  assert {row["id"] for row in response.json()["tools"]} == before | {
    "submit_query_result", "extension.test"
  }
  schema = client.get("/agent-tools/submit_query_result").json()
  assert schema["id"] == "submit_query_result"
  assert schema["input_schema"]["required"] == ["answer"]
"""
  subprocess.run([sys.executable, "-c", probe], check=True)  # noqa: S603


def test_runtime_bootstrap_exposes_delivery_tool_to_query_execution(
  monkeypatch, async_runner
):
  from unittest.mock import AsyncMock, Mock

  import pytest

  import run
  from app.business.sink.agent_query import AgentQuerySink
  from inkcre_core.business.agent import AgentManager, InMemoryThreadPersistenceBackend
  from inkcre_core.business.info_base.storage import StorageManager
  from inkcre_core.schemas.agent import AgentDefinitionModel
  from inkcre_core.schemas.ai import AssistantMessage, ToolCall
  from inkcre_core.schemas.job import JobModel
  from inkcre_core.schemas.sink import SinkModel

  class StopBeforeDatabaseSetup(Exception):
    pass

  monkeypatch.setattr(AgentManager, "_TOOLS", {})
  monkeypatch.setattr(AgentManager, "_persistence", InMemoryThreadPersistenceBackend())
  monkeypatch.setattr(run.PeerManager, "register_self", AsyncMock())
  monkeypatch.setattr(run.PeerManager, "setup_builtin_outbounds", Mock())
  monkeypatch.setattr(run.PeerManager, "register_inbound", Mock())
  monkeypatch.setattr(run, "initialize_telemetry", AsyncMock())
  monkeypatch.setattr(
    StorageManager,
    "setup_builtin_storages_async",
    AsyncMock(side_effect=StopBeforeDatabaseSetup),
  )

  result = {"answer": "Observed answer", "references": [{"type": "block", "id": 42}]}
  monkeypatch.setattr(
    AgentManager,
    "get_definition",
    AsyncMock(
      return_value=AgentDefinitionModel(
        id=7,
        name="Query Agent",
        model=1,
        system_prompt="Answer the query.",
        tools=("submit_query_result",),
        max_model_calls_per_turn=2,
      )
    ),
  )
  monkeypatch.setattr(
    run.AIManager,
    "chat",
    AsyncMock(
      side_effect=[
        AssistantMessage(
          tool_calls=(ToolCall(id="submit", tool="submit_query_result", arguments=result),)
        ),
        AssistantMessage(content="Done"),
      ]
    ),
  )

  sink = AgentQuerySink(SinkModel(id=1, type="core.agent-query.v1", config={"agent": 7}))
  job = JobModel(id=1, type="core.sink.agent-query.v1")
  with pytest.raises(StopBeforeDatabaseSetup):
    async_runner.run(run.bootstrap_runtime(run.api_app))
  async_runner.run(sink.execute(job, "Read the evidence"))
  assert job.state == {"result": result, "termination": "completed"}
