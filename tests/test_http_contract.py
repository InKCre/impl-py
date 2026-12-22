import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.routes import agent, block, cron, relation
from inkcre_core.auth import create_peer_jwt

from run import api_app, settings


def test_published_routes_match_the_application() -> None:
  contract = Path(__file__).parents[1] / "contracts/http/openapi.json"
  assert api_app.openapi() == json.loads(contract.read_text()), (
    "Regenerate the public contract with pdm run python scripts/generate-openapi.py"
  )


def test_import_does_not_start_peer_or_connect(tmp_path: Path) -> None:
  subprocess.run(  # noqa: S603
    [
      sys.executable,
      "-I",
      "-B",
      "-c",
      """
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
sys.modules["inkcre_core.business.retrieval_program"] = None
read_text = Path.read_text
def read_startup_resource(path, *args, **kwargs):
  assert path.name != "retrieval.pyi"
  return read_text(path, *args, **kwargs)

with (
  patch("socket.socket.connect") as connect,
  patch("socket.socket.listen") as listen,
  patch.object(Path, "read_text", read_startup_resource),
):
  from run import CORE, scheduler
  from inkcre_core.business.agent import register_core_agent_tools
  register_core_agent_tools()
  connect.assert_not_called()
  listen.assert_not_called()
  assert not scheduler.running and not CORE.accepting_jobs
""",
      str(Path(__file__).resolve().parents[1]),
    ],
    cwd=tmp_path,
    env={
      "HOME": str(tmp_path),
      "INKCRE_ENV_FILE": "",
      "DATABASE_URL": "postgresql+psycopg://test@127.0.0.1:1/test",
      "JWT_SECRET": "isolated-import-test-without-credentials",
      "OBSRV__LOGGING_BACKEND": "none",
    },
    check=True,
    timeout=30,
  )
  assert not list(tmp_path.iterdir())


def test_peer_routes_require_authentication_before_validation_or_dispatch(
  monkeypatch,
) -> None:
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  client = TestClient(api_app)
  for path, operations in api_app.openapi()["paths"].items():
    if path in {"/livez", "/readyz"}:
      continue
    for method in operations:
      response = client.request(method, path)
      assert response.status_code == 401, (method, path, response.status_code)
      assert response.headers["www-authenticate"] == "Bearer"


def test_patch_errors_identify_only_the_submitted_field() -> None:
  app = FastAPI()
  for route in (agent, block, cron, relation):
    app.include_router(route.ROUTER)
  client = TestClient(app)
  for path, field, value in (
    ("/blocks/1", "content", None),
    ("/relations/1", "from_block_id", None),
    ("/agents/1", "max_model_calls_per_turn", 0),
    ("/crons/1", "enabled", None),
    ("/crons/1", "schedule", ""),
  ):
    response = client.patch(path, json={field: value})
    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", field]]


def test_relation_names_are_canonical_for_new_and_existing_producers() -> None:
  from inspect import signature

  from inkcre_core.schemas.info_base.main import GraphRelationForm
  from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel

  legacy = {"from_": 11, "to_": 22, "content": "next"}
  current = {"from_block_id": 11, "to_block_id": 22, "content": "next"}
  for model in (RelationCreateForm, GraphRelationForm, RelationModel):
    assert signature(model).parameters.keys() == model.model_fields.keys()
  for model in (RelationCreateForm, GraphRelationForm):
    assert set(model.model_json_schema()["properties"]) == current.keys()
    assert model.model_validate(legacy).model_dump() == current
    assert model.model_validate(current).model_dump() == current

  # Previously distributed extensions still pass the old constructor keywords.
  row = RelationModel(**legacy)
  assert (row.from_, row.to_) == (row.from_block_id, row.to_block_id) == (11, 22)
  assert row.model_dump(exclude={"id", "updated_at"}) == current


def test_contradictory_relation_names_do_not_silently_change_the_graph() -> None:
  app = FastAPI()
  app.include_router(relation.ROUTER)
  conflict = {"from_": 1, "from_block_id": 2, "to_block_id": 3, "content": "next"}
  assert TestClient(app).post("/relations", json=conflict).status_code == 422


def test_environment_application_drains_response_background_work(monkeypatch, async_runner):
  import asyncio
  from datetime import datetime, timezone
  from unittest.mock import AsyncMock

  import httpx
  import run
  from app.middleware import create_peer_jwt
  from inkcre_core.schemas.job import JobModel

  background = asyncio.Event()
  release = asyncio.Event()
  close = AsyncMock()

  async def notify():
    background.set()
    await release.wait()

  job = JobModel(
    id=9, type="test", timeout_seconds=20, created_at=datetime.now(timezone.utc)
  )
  monkeypatch.setattr(run, "RUNTIME_STATUS", SimpleNamespace(ready=True))
  monkeypatch.setattr(run, "_PEER_EXECUTION_OPEN", True)
  monkeypatch.setattr(run, "_REQUESTS_DRAINED", asyncio.Event())
  monkeypatch.setattr(run.JobManager, "create", AsyncMock(return_value=job))
  monkeypatch.setattr(run.JobManager, "notify_worker", notify)
  monkeypatch.setattr(run.JobManager, "shutdown", AsyncMock())
  monkeypatch.setattr(run, "drain_scheduler", AsyncMock())
  monkeypatch.setattr(run.SinkManager, "shutdown", AsyncMock())
  monkeypatch.setattr(
    run.EXTENSION_HOST, "close_running_for_environment_application", close
  )

  async def scenario():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=api_app),
      base_url="http://test",
      headers={"Authorization": "Bearer " + create_peer_jwt(run.settings.jwt_secret)},
    ) as client:
      request = asyncio.create_task(client.post("/jobs", json={"type": "test"}))
      await asyncio.wait_for(background.wait(), 2)
      pause = asyncio.create_task(run.pause_peer_execution())
      try:
        await asyncio.sleep(0)
        assert (await client.get("/jobs")).status_code == 503
        assert (await client.get("/livez")).status_code == 200
        assert (await client.get("/extension-management/no-such-route")).status_code != 503
        close.assert_not_awaited()
      finally:
        release.set()
        await asyncio.wait_for(pause, 2)
      assert (await request).status_code == 201
      close.assert_awaited_once()

  async_runner.run(scenario())


@pytest.mark.parametrize(
  "body",
  [
    {},
    {"script": []},
    {"script": 12},
    {"script": ""},
    {"script": "42", "session": "invalid"},
    {"script": "42", "unexpected": True},
    {"program": {"version": 1, "steps": [], "output": "unused"}},
  ],
)
def test_retrieval_program_parameter_errors_are_422(body, monkeypatch):
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))

  async def unexpected(*args, **kwargs):
    pytest.fail("Invalid requests must be rejected before calling the program")

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.run_retrieval_program", unexpected
  )
  response = TestClient(api_app).post(
    "/retrieval/programs",
    headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"},
    json=body,
  )
  assert response.status_code == 422
  assert response.json()["kind"] == "preflight"
