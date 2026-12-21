import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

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
