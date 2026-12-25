import httpx
import pytest
from fastapi import FastAPI

from app.middleware import create_peer_jwt
from app.settings import settings


def test_upload_rejects_oversize_before_persistence(async_runner, monkeypatch):
  from app.routes import file
  from run import core_router

  api_app = FastAPI()
  api_app.include_router(core_router)

  monkeypatch.setattr(file, "MAX_FILE_BYTES", 8)

  async def chunks():
    yield b"12345"
    yield b"67890"

  async def exercise():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=api_app),
      base_url="http://test",
      headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"},
    ) as client:
      params = {"filename": "sample.csv"}
      fixed = await client.post("/files", params=params, content=b"1234567890")
      assert fixed.status_code == 413
      streamed = await client.post("/files", params=params, content=chunks())
      assert streamed.status_code == 413
      invalid = await client.post(
        "/files", params={"filename": "../sample.csv"}, content=b""
      )
      assert invalid.status_code == 422

  async_runner.run(exercise())


def test_empty_file_has_no_detected_media_type():
  from inkcre_core.business.info_base.resolver.inspection import detect_media_type

  assert detect_media_type(b"") is None


def test_upload_identifies_office_files_by_name(async_runner, monkeypatch):
  from types import SimpleNamespace

  from app.routes import file
  from run import core_router

  async def upload(data, filename, media_type):
    return SimpleNamespace(id=1), False

  monkeypatch.setattr(file, "upload_file", upload)
  api_app = FastAPI()
  api_app.include_router(core_router)

  async def exercise():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=api_app),
      base_url="http://test",
      headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"},
    ) as client:
      response = await client.post(
        "/files", params={"filename": "statement.XLSX"}, content=b"PK\x03\x04"
      )
      assert response.json()["media_type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
      )

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("change", ["pointer", "filename", "media_type"])
def test_upload_rechecks_edited_candidates(async_runner, change):
  from inkcre_core.business.info_base.files import store_file
  from inkcre_core.persistence.info_base.uow import graph_uow
  from run import core_router

  api_app = FastAPI()
  api_app.include_router(core_router)

  async def exercise():
    filename = f"review-{change}.csv"
    data = b"first,1"
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=api_app),
      base_url="http://test",
      headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"},
    ) as client:

      async def upload():
        response = await client.post("/files", params={"filename": filename}, content=data)
        assert response.status_code == 200
        return response.json()

      original = await upload()
      async with graph_uow() as graph:
        block = await graph.blocks.get(original["id"])
        assert block is not None
        metadata = block.file_metadata
        assert metadata is not None and metadata.origin is not None
        pointer = block.storage_pointer
        if change == "pointer":
          other = await store_file(graph, b"other,2", filename, "text/csv")
          pointer = other.storage_pointer
        elif change == "filename":
          metadata = metadata.model_copy(update={"filename": "renamed.csv"})
        else:
          metadata = metadata.model_copy(update={"media_type": "application/octet-stream"})
      patched = await client.patch(
        f"/blocks/{original['id']}", json={"content": metadata.wrap(pointer)}
      )
      assert patched.status_code == 200

      replacement = await upload()
      assert replacement["id"] != original["id"]
      assert not replacement["reused"]
      repeat = await upload()
      assert repeat["id"] == replacement["id"]
      assert repeat["reused"]

  async_runner.run(exercise())
