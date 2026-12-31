import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.routes import agent, block, cron, relation
from app.business.extension import EXTENSION_HOST
from app.runtime import RuntimePhase, RuntimeStatus
from inkcre_core.auth import create_peer_jwt
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.extension import ExtensionPeerStatus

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


def test_unavailable_runtime_tells_clients_when_to_retry(monkeypatch) -> None:
  client = TestClient(api_app)
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=False))
  starting = client.get("/extensions")
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  monkeypatch.setattr("run._PEER_EXECUTION_OPEN", False)
  paused = client.get("/peers/self")

  for response in (starting, paused):
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "3"
  assert starting.json() == {"detail": "Peer runtime is not ready"}


def test_startup_exposes_read_only_extension_status_after_database_is_ready(monkeypatch):
  from unittest.mock import AsyncMock

  peer_id = UUID(int=1)
  runtime = RuntimeStatus(RuntimePhase.STARTING, step="extension_environment")
  status = AsyncMock(
    return_value=ExtensionPeerStatus(
      peer_id=peer_id, supported_distributions=("python",), extensions=()
    )
  )
  manage = AsyncMock()
  monkeypatch.setattr("run.RUNTIME_STATUS", runtime)
  monkeypatch.setattr(PeerManager, "get_current_peer_ref", lambda: peer_id)
  monkeypatch.setattr(EXTENSION_HOST, "status", status)
  monkeypatch.setattr(EXTENSION_HOST, "manage_local", manage)
  database = SimpleNamespace(ready=False)
  monkeypatch.setattr(api_app.state, "database_readiness", database, raising=False)
  client = TestClient(api_app)
  path = "/extension-management/v2"
  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}

  waiting = client.post(path, json={"action": "status"}, headers=headers)
  assert waiting.status_code == 503
  assert "extensions" not in waiting.json()
  status.assert_not_awaited()

  database.ready = True
  assert client.post(path, json={"action": "status"}).status_code == 401
  restoring = client.post(path, json={"action": "status"}, headers=headers)
  assert restoring.status_code == 503
  assert restoring.headers["Retry-After"] == "3"
  assert restoring.json()["runtime"]["step"] == "extension_environment"
  assert restoring.json()["runtime"]["extensions_completed"] == 0
  runtime.step = "extensions"
  runtime.complete_extension()
  api_app.state.database_readiness = SimpleNamespace(ready=True, as_dict=lambda: {})
  health = client.get("/readyz")
  assert health.status_code == 503
  assert health.json()["runtime"]["extensions_completed"] == 1
  assert restoring.json()["extensions"] == []
  status.assert_awaited_once_with(peer_id, None, startup=True)

  action = {"action": "enable", "extension": "inkcre/accounting"}
  assert client.post(path, json=action, headers=headers).status_code == 503
  manage.assert_not_awaited()


def test_extension_status_routes_to_the_requested_peer_and_preserves_retry_after(
  monkeypatch,
):
  target = UUID(int=2)
  requests = []

  async def delegate(capability, payload, *, route_to_peer):
    requests.append((capability, payload, route_to_peer))
    if len(requests) == 1:
      return {
        "status": 503,
        "headers": {"retry-after": ["3"]},
        "body": {"detail": "Peer runtime is not ready"},
      }
    return {
      "status": 200,
      "body": {
        "peer_id": str(target),
        "supported_distributions": ["python"],
        "extensions": [],
      },
    }

  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  monkeypatch.setattr(PeerManager, "delegate", delegate)
  client = TestClient(api_app)
  url = f"/extensions/inkcre/accounting/status?route_to_peer={target}"
  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}

  reloading = client.get(url, headers=headers)
  assert reloading.status_code == 503
  assert reloading.headers["Retry-After"] == "3"
  assert reloading.json() == {"detail": "Peer runtime is not ready"}
  ready = client.get(url, headers=headers)
  assert ready.status_code == 200
  assert ready.json()["peer_id"] == str(target)
  assert (
    requests
    == [
      (
        "core.extension.management.v2",
        {"body": {"action": "status", "extension": "inkcre/accounting"}},
        target,
      )
    ]
    * 2
  )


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


def test_invalid_legacy_and_malformed_configs_do_not_echo_credentials():
  import pydantic
  from app.routes import deployment_config, extension, sink, source
  from inkcre_core.business.info_base.resolver.video import (
    VIDEO_RESOLVER_CONFIG_KEY,
    VIDEO_RESOLVER_CONFIG_SCHEMA,
    VideoResolverConfig,
  )

  credentials = {"api_key": "fake-api-key", "password": "fake-password", "username": "user"}
  invalid = {"subtitle_lookup": {**credentials, "languages": None}, "text_model": 3}
  for bad_value in (invalid, {**invalid, "unexpected": credentials}):
    with pytest.raises(pydantic.ValidationError) as error:
      VideoResolverConfig.model_validate(bad_value)
    assert credentials["api_key"] not in str(error.value)
    assert credentials["password"] not in str(error.value)
  app = FastAPI()
  for module in (deployment_config, extension, source, sink):
    app.include_router(module.ROUTER)
  client = TestClient(app)
  for method, path in (
    ("POST", "/sources"),
    ("POST", "/sinks"),
    ("PUT", "/extensions/test/example/config"),
  ):
    response = client.request(method, path, json=[credentials])
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body"]
    assert credentials["api_key"] not in response.text
  for body in (
    {"value": invalid},
    {
      "schema": VIDEO_RESOLVER_CONFIG_SCHEMA,
      "value": {**invalid, "subtitle_lookup": [credentials]},
    },
  ):
    response = client.put(f"/configs/{VIDEO_RESOLVER_CONFIG_KEY}", json=body)
    assert response.status_code == 422
    assert credentials["api_key"] not in response.text
    assert credentials["password"] not in response.text


async def test_environment_application_drains_response_background_work(monkeypatch):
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
  monkeypatch.setattr(run, "stop_workers", AsyncMock())
  monkeypatch.setattr(
    run.EXTENSION_HOST, "close_running_for_environment_application", close
  )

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


def test_only_feature_and_program_search_are_exposed(monkeypatch):
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  client = TestClient(
    api_app, headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  )
  paths = api_app.openapi()["paths"]
  for path in (
    "/retrieval/lexical",
    "/retrieval/semantic",
    "/retrieval/media",
    "/lexical-retrieval",
    "/lexical-retrieval/targets",
    "/semantic-retrieval",
  ):
    assert path not in paths
    assert client.post(path, json={"query": "example"}).status_code == 404
  assert {"/retrieval/features", "/retrieval/programs"} <= paths.keys()
  for legacy in ({"options": {"limit": 1}}, {"mode": "hybrid"}):
    assert (
      client.post(
        "/retrieval/features", json={"query": "example", "features": ["semantic"], **legacy}
      ).status_code
      == 422
    )


def test_feature_query_preserves_provider_backoff(monkeypatch):
  from inkcre_core.business.ai.contracts import AIRateLimited
  from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager

  async def throttled(*args, **kwargs):
    raise AIRateLimited(73)

  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  monkeypatch.setattr(SemanticRetrievalManager, "prepare_query", throttled)
  client = TestClient(
    api_app, headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  )
  response = client.post(
    "/retrieval/features", json={"query": "example", "features": ["semantic"]}
  )
  assert response.status_code == 200
  page = response.json()
  assert page["status"] == "failed"
  assert page["errors"][0]["code"] == "rate_limited"
  assert page["errors"][0]["retry_after"] == 73
