import uuid

import fastapi
from fastapi.testclient import TestClient

from app.core import CoreMiddleware
from app.routes.extension import ROUTER
from inkcre_core.business.peer import PeerManager


def test_selection_forwards_a_distribution_unknown_to_python(
  monkeypatch, application_core_scope
):
  peer = uuid.uuid4()
  remote_status = {
    "peer_id": str(peer),
    "supported_distributions": ["kotlin_apk"],
    "extensions": [
      {
        "name": "inkcre/capture",
        "peer_id": str(peer),
        "distribution": "kotlin_apk",
        "version": "0.1.0",
        "enabled": False,
        "config_schema": None,
        "supported_distributions": ["kotlin_apk"],
        "loaded_version": None,
        "running": False,
        "restart_required": False,
        "operation": None,
        "error": None,
      }
    ],
  }

  async def delegate(capability, request, *, route_to_peer):
    assert capability == "core.extension.management.v2"
    assert route_to_peer == peer
    assert request == {
      "body": {
        "action": "select",
        "extension": "inkcre/capture",
        "distribution": "kotlin_apk",
        "version": "0.1.0",
      }
    }
    return {"status": 200, "body": remote_status}

  monkeypatch.setattr(PeerManager, "delegate", staticmethod(delegate))
  app = fastapi.FastAPI()
  app.add_middleware(CoreMiddleware, core=application_core_scope)
  app.include_router(ROUTER)
  with TestClient(app) as client:
    response = client.post(
      "/extensions/inkcre/capture/selection",
      params={"route_to_peer": str(peer)},
      json={"distribution": "kotlin_apk", "version": "0.1.0"},
    )

  assert response.status_code == 200
  assert response.json() == remote_status
