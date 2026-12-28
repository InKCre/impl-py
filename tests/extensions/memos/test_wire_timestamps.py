import datetime

import fastapi
from fastapi.testclient import TestClient
import pytest

from extensions.memos import Extension
from extensions.memos.auth import require_memos_pat
from extensions.memos.config import MemosConfig
from extensions.memos.family import (
  CanonicalAttachment,
  CanonicalMemo,
  MemoApplicationService,
  MemoPage,
  SolvedAttachment,
  SolvedMemo,
)


@pytest.fixture
def client():
  app = fastapi.FastAPI()
  router = fastapi.APIRouter()
  Extension._register_apis(router)
  app.include_router(router)
  app.dependency_overrides[require_memos_pat] = MemosConfig
  with TestClient(app) as client:
    yield client


def test_memo_list_serializes_memo_and_attachment_timestamps_to_seconds(
  client, monkeypatch
):
  created = datetime.datetime(2026, 8, 1, 8, 0, 0, 913000, tzinfo=datetime.UTC)
  updated = created + datetime.timedelta(seconds=1)
  solved = SolvedMemo(
    block_id=1,
    canonical=CanonicalMemo(body="fixture", created_at=created, updated_at=updated),
    attachments=(
      SolvedAttachment(
        block_id=2,
        content_block_id=3,
        canonical=CanonicalAttachment(
          filename="fixture.txt", media_type="text/plain", size=7, created_at=created
        ),
      ),
    ),
  )

  async def list_top_level(**_):
    return MemoPage(memos=(solved,), next_cursor=None)

  monkeypatch.setattr(MemoApplicationService, "list_top_level", list_top_level)

  response = client.get("/api/v1/memos", params={"filter": 'creator == "users/inkcre"'})

  assert response.status_code == 200
  (memo,) = response.json()["memos"]
  assert memo["createTime"] == "2026-08-01T08:00:00Z"
  assert memo["updateTime"] == "2026-08-01T08:00:01Z"
  (attachment,) = memo["attachments"]
  assert attachment["createTime"] == "2026-08-01T08:00:00Z"


def test_memo_create_keeps_fractional_input_at_storage_boundary(client, monkeypatch):
  async def create(canonical, **_):
    expected = datetime.datetime(2026, 8, 1, 8, 0, 0, 913000, tzinfo=datetime.UTC)
    assert canonical.created_at == canonical.updated_at == expected
    return SolvedMemo(block_id=1, canonical=canonical)

  monkeypatch.setattr(MemoApplicationService, "create", create)

  response = client.post(
    "/api/v1/memos",
    json={"content": "fixture", "createTime": "2026-08-01T16:00:00.913+08:00"},
  )

  assert response.status_code == 200
  assert response.json()["createTime"] == "2026-08-01T08:00:00Z"


def test_moememos_create_and_edit_keep_independent_timestamps(client, monkeypatch):
  created = datetime.datetime(2026, 11, 1, 8, 0, 0, 913000, tzinfo=datetime.UTC)
  updated = datetime.datetime(2026, 12, 1, 8, 0, 1, 340000, tzinfo=datetime.UTC)
  original = CanonicalMemo(body="fixture", created_at=created, updated_at=updated)

  async def create(canonical, **_):
    assert canonical == original
    return SolvedMemo(block_id=1, canonical=canonical)

  async def update(block_id, patch, **_):
    return SolvedMemo(block_id=block_id, canonical=patch.apply(original))

  monkeypatch.setattr(MemoApplicationService, "create", create)
  monkeypatch.setattr(MemoApplicationService, "update", update)
  payload = {
    "content": "fixture",
    "createTime": "2026-11-01T16:00:00.913+08:00",
    "updateTime": "2026-12-01T08:00:01.340Z",
    "attachments": [],
    "visibility": "PRIVATE",
  }
  response = client.post("/api/v1/memos", json=payload)
  assert response.status_code == 200, response.text
  assert response.json()["createTime"] == "2026-11-01T08:00:00Z"
  assert response.json()["updateTime"] == "2026-12-01T08:00:01Z"
  path = "/api/v1/memos/1"
  payload["createTime"] = "2026-10-31T12:00:00+08:00"
  payload["updateTime"] = "2026-12-02T08:00:00Z"
  edited = client.patch(
    path, params={"updateMask": "create_time,update_time,location"}, json=payload
  )
  assert edited.status_code == 200, edited.text
  assert edited.json()["createTime"] == "2026-10-31T04:00:00Z"
  assert edited.json()["updateTime"] == "2026-12-02T08:00:00Z"
  masked = client.patch(path, params={"updateMask": "update_time"}, json=payload)
  assert masked.json()["createTime"] == response.json()["createTime"]
  assert masked.json()["updateTime"] == edited.json()["updateTime"]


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
