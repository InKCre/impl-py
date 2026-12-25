import httpx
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
