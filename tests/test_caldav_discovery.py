from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

import run


@pytest.mark.parametrize("root_path", ["", "/peer"])
def test_caldav_discovery_tracks_the_running_extension(monkeypatch, root_path):
  client = TestClient(run.api_app, root_path=root_path, follow_redirects=False)
  endpoint = "/.well-known/caldav"
  assert client.request("PROPFIND", endpoint).status_code == 404

  monkeypatch.setitem(run.EXTENSION_HOST.running, "inkcre/caldav", SimpleNamespace())
  for method in ("GET", "HEAD", "OPTIONS", "PROPFIND"):
    response = client.request(method, endpoint)
    assert response.status_code == 307
    assert response.headers["Location"] == f"{root_path}/caldav/"

  monkeypatch.delitem(run.EXTENSION_HOST.running, "inkcre/caldav")
  assert client.request("PROPFIND", endpoint).status_code == 404
