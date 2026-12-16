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
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
with patch("socket.socket.connect") as connect, patch("socket.socket.listen") as listen:
  from run import CORE, scheduler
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
  "step",
  [
    {"op": "filter", "from": "s", "resolver": {"eq": "core.text.v1"}},
    {"op": "filter", "from": "s", "storage": {"eq": -2}},
    {"op": "filter", "from": "s", "storage": "-2"},
    {"op": "filter", "from": "s", "resolver": None},
    {"op": "filter", "from": "s", "storage": None},
    {"op": "feature", "features": ["lexical"], "query": "q", "filters": {"storage": -2}},
    {"op": "feature", "features": ["lexical"], "query": "q", "filters": {"resolver": "r"}},
    {
      "op": "feature",
      "features": ["lexical"],
      "query": "q",
      "filters": {"storage": {"eq": True}},
    },
    {"op": "feature", "features": ["lexical"], "query": "q", "filters": None},
    {"op": "feature", "features": ["semantic"], "query": "q", "profile": "3"},
    {"op": "feature", "features": ["semantic"], "query": "q", "profile": None},
    {"op": "fuse", "inputs": ["s"], "weights": [-1]},
    {"op": "fuse", "inputs": ["s"], "weights": None},
    {"op": "propagate", "from": "s", "decay": float("inf")},
  ],
)
def test_retrieval_program_parameter_errors_are_422(step, monkeypatch):
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))

  async def unexpected_read(*args, **kwargs):
    pytest.fail("Invalid programs must be rejected before reading")

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.get_entity_records", unexpected_read
  )
  client = TestClient(api_app)
  response = client.post(
    "/retrieval/programs",
    headers={
      "Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}",
      "Content-Type": "application/json",
    },
    content=json.dumps(
      {
        "program": {
          "version": 1,
          "steps": [
            {"id": "s", "op": "seed", "entities": ["block:1"]},
            {"id": "q", **step},
          ],
          "output": "q",
        },
      }
    ).replace("Infinity", "1e400"),
  )
  assert response.status_code == 422
  assert response.json()["detail"][0]["type"] == "invalid_arguments"
