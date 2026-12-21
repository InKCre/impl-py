from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.business.extension import EXTENSION_HOST, EXTENSION_MANAGEMENT_CAPABILITY
from app.routes.extension import ROUTER
from inkcre_core.business.peer import PeerManager, PeerOutcomeUnknown


LOCAL_PEER = UUID(int=1)
TARGET_PEER = UUID(int=2)


@pytest.fixture
def management_client(monkeypatch):
  monkeypatch.setattr(PeerManager, "get_current_peer_ref", lambda: LOCAL_PEER)
  monkeypatch.setattr(
    EXTENSION_HOST, "manage_local", AsyncMock(side_effect=AssertionError("Local fallback"))
  )
  app = FastAPI()
  app.include_router(ROUTER)
  with TestClient(app, raise_server_exceptions=False) as client:
    yield client


@pytest.mark.parametrize(
  ("method", "path", "body"),
  [
    ("POST", "selection", {"distribution": "python", "version": "1.2.3"}),
    ("DELETE", "selection", None),
    ("POST", "enable", None),
    ("POST", "disable", None),
  ],
)
def test_unavailable_target_peer_returns_service_unavailable(
  management_client, monkeypatch, method, path, body
):
  candidates = AsyncMock(return_value=())
  monkeypatch.setattr(PeerManager, "_candidates", candidates)

  response = management_client.request(
    method,
    f"/extensions/example/reader/{path}",
    params={"route_to_peer": str(TARGET_PEER)},
    json=body,
  )

  assert response.status_code == 503
  assert str(TARGET_PEER) in response.json()["detail"]
  assert "unavailable for extension management" in response.json()["detail"]
  candidates.assert_awaited_once_with(EXTENSION_MANAGEMENT_CAPABILITY, TARGET_PEER)


@pytest.mark.parametrize(
  ("result", "error", "expected"),
  [
    (
      {"status": 409, "body": {"detail": "Extension is still enabled"}},
      None,
      (409, "Extension is still enabled"),
    ),
    (
      {"status": 200, "body": {}},
      None,
      (502, "Extension management Peer returned an invalid response"),
    ),
    (
      None,
      PeerOutcomeUnknown("simulated timeout"),
      (502, f"Could not confirm the extension management result on Peer {TARGET_PEER}"),
    ),
  ],
)
def test_delegated_extension_management_errors(
  management_client, monkeypatch, result, error, expected
):
  dispatch = AsyncMock(return_value=result, side_effect=error)
  monkeypatch.setattr(PeerManager, "delegate", dispatch)

  response = management_client.post(
    "/extensions/example/reader/disable", params={"route_to_peer": str(TARGET_PEER)}
  )

  assert (response.status_code, response.json()["detail"]) == expected
  dispatch.assert_awaited_once()


@pytest.mark.parametrize(
  "source",
  [{}, {"source_repository": None}, {"source_repository": "https://github.com/owner/repo"}],
)
def test_delegated_selection_preserves_repository_intent(
  management_client, monkeypatch, source
):
  dispatch = AsyncMock(return_value={"status": 409, "body": {"detail": "enabled"}})
  monkeypatch.setattr(PeerManager, "delegate", dispatch)
  body = {"distribution": "python", "version": "1.2.3", **source}
  response = management_client.post(
    "/extensions/example/reader/selection",
    params={"route_to_peer": str(TARGET_PEER)},
    json=body,
  )
  assert response.status_code == 409
  (call,) = dispatch.await_args_list
  assert call.args[1]["body"] == {
    "action": "select",
    "extension": "example/reader",
    **body,
  }


@pytest.mark.parametrize(
  "path", ["/extensions/example/reader/disable", "/extension-management/v2"]
)
def test_management_not_found_is_typed(management_client, monkeypatch, path):
  from app.business.extension.errors import ExtensionNotInstalledError

  local = AsyncMock(side_effect=ExtensionNotInstalledError("unknown reader"))
  monkeypatch.setattr(EXTENSION_HOST, "manage_local", local)
  command = {"action": "disable", "extension": "example/reader"}
  response = management_client.post(path, json=command)
  assert response.status_code == 404
  assert response.json() == {"detail": "unknown reader"}
  local.assert_awaited_once()
