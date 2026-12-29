import fastapi
from fastapi.testclient import TestClient
import pytest

from extensions.memos import Extension
from extensions.memos.auth import require_memos_pat
from extensions.memos.config import MemosConfig


@pytest.fixture
def client():
  app = fastapi.FastAPI()
  router = fastapi.APIRouter()
  Extension._register_apis(router)
  app.include_router(router)
  app.dependency_overrides[require_memos_pat] = MemosConfig
  with TestClient(app) as client:
    yield client


@pytest.mark.parametrize("field", ["createTime", "updateTime"])
def test_memo_timestamps_require_timezone(client, field):
  payload = {"content": "fixture", field: "2026-12-28T21:16:41"}
  assert client.post("/api/v1/memos", json=payload).status_code == 400
  assert client.patch("/api/v1/memos/1", json=payload).status_code == 400


@pytest.mark.parametrize("payload", [{}, {"createTime": None}])
def test_selected_creation_time_cannot_be_cleared(client, payload):
  response = client.patch(
    "/api/v1/memos/1", params={"updateMask": "create_time"}, json=payload
  )
  assert response.status_code == 400


def test_memos_validation_records_safe_rejection_metadata(client, monkeypatch):
  from extensions.memos.products.memos.v0_29_1 import backend

  events = []
  monkeypatch.setattr(
    backend, "emit_event", lambda name, attrs: events.append((name, attrs))
  )
  for field, reason in (("updateTime", "updateTime"), ("private-key", "other")):
    response = client.post(
      "/api/v1/memos", json={"content": "private-body", field: "private-value"}
    )
    assert response.status_code == 400
    assert "private-value" not in response.text
    name, attrs = events[-1]
    assert name == "memos.validation"
    assert attrs["reason"] == reason
    assert attrs["error.type"]
  assert "private-" not in str(events)
