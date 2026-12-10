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
