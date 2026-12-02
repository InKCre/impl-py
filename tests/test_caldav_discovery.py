from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

import run
from app.runtime import RuntimePhase


@pytest.fixture
def ready_client(monkeypatch, root_path):
  monkeypatch.setattr(run.RUNTIME_STATUS, "phase", RuntimePhase.READY)
  return TestClient(run.api_app, root_path=root_path, follow_redirects=False)


@pytest.mark.parametrize("root_path", ["", "/peer"])
def test_caldav_discovery_tracks_the_running_extension(
  monkeypatch, root_path, ready_client
):
  endpoint = "/.well-known/caldav"
  assert ready_client.request("PROPFIND", endpoint).status_code == 404

  monkeypatch.setitem(run.EXTENSION_HOST.running, "inkcre/caldav", SimpleNamespace())
  for method in ("GET", "HEAD", "OPTIONS", "PROPFIND"):
    response = ready_client.request(method, endpoint)
    assert response.status_code == 307
    assert response.headers["Location"] == f"{root_path}/caldav/"

  monkeypatch.delitem(run.EXTENSION_HOST.running, "inkcre/caldav")
  assert ready_client.request("PROPFIND", endpoint).status_code == 404


def test_caldav_discovery_waits_for_runtime(monkeypatch):
  monkeypatch.setattr(run.RUNTIME_STATUS, "phase", RuntimePhase.STARTING)
  monkeypatch.setitem(run.EXTENSION_HOST.running, "inkcre/caldav", SimpleNamespace())

  client = TestClient(run.api_app, follow_redirects=False)
  assert client.request("PROPFIND", "/.well-known/caldav").status_code == 503
