"""Exercise the S3 storage driver over HTTP against disposable gofakes3."""

import os
import re
import subprocess
import time
from uuid import UUID

import aiohttp
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.business.info_base.storage import StorageManager, remote
from inkcre_core.business.info_base.storage.remote import StorageRequestError
from inkcre_core.business.info_base.storage.s3 import S3Storage
from inkcre_core.persistence.info_base.storage import StorageRepository
from inkcre_core.schemas.info_base.storage import StorageModel


pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def s3_endpoint(tmp_path_factory):
  binary = os.getenv("INKCRE_TEST_GOFAKES3")
  if not binary:
    pytest.skip("run pdm run test:s3 to use gofakes3")

  log = tmp_path_factory.mktemp("gofakes3") / "server.log"
  with (
    log.open("wb") as output,
    subprocess.Popen(  # noqa: S603 - opt-in local test executable.
      [
        binary,
        "-host",
        "127.0.0.1:0",
        "-backend",
        "memory",
        "-initialbucket",
        "inkcre-test",
        "-quiet",
      ],
      stdout=output,
      stderr=subprocess.STDOUT,
    ) as process,
  ):
    try:
      deadline = time.monotonic() + 5
      while process.poll() is None and time.monotonic() < deadline:
        match = re.search(r"using port: (\d+)\b", log.read_text())
        if match:
          yield f"http://127.0.0.1:{match[1]}/inkcre-test"
          return
        time.sleep(0.025)
      pytest.fail(f"gofakes3 did not start:\n{log.read_text()}")
    finally:
      if process.poll() is None:
        process.terminate()
        try:
          process.wait(timeout=5)
        except subprocess.TimeoutExpired:
          process.kill()
          process.wait(timeout=5)


@pytest.fixture
def s3_storage(s3_endpoint):
  storage = StorageManager.from_record(
    StorageModel(
      id=1,
      type="s3",
      config={
        "endpoint": s3_endpoint,
        "region": "us-east-1",
        "access_key_id": "local-test",
        "secret_access_key": "local-test",
      },
    )
  )
  assert isinstance(storage, S3Storage)
  return storage


def test_s3_round_trip(s3_storage, async_runner):
  async def run():
    async with AsyncSession() as session:
      repository = StorageRepository(session)
      original = b"\x00original\xff"
      pointer = await s3_storage.create_content(original, repository)
      assert await s3_storage.read_content(pointer, repository) == original
      assert await s3_storage.update_content(pointer, b"", repository)
      assert await s3_storage.read_content(pointer, repository) == b""
      assert await s3_storage.delete_content(pointer, repository)
      with pytest.raises(LookupError):
        await s3_storage.read_content(pointer, repository)
      assert not await s3_storage.update_content(pointer, b"no recreation", repository)

  async_runner.run(run())


def test_s3_conditional_create_preserves_existing_bytes(
  s3_storage, async_runner, monkeypatch
):
  async def run():
    original = b"original"
    pointer = await s3_storage.write_content(original, None)
    monkeypatch.setattr(remote, "uuid4", lambda: UUID(pointer))
    with pytest.raises(StorageRequestError, match="HTTP 412"):
      await s3_storage.write_content(b"colliding write", None)
    assert await s3_storage.get_raw_content(pointer) == original

  async_runner.run(run())


def test_s3_conditional_update_preserves_newer_bytes(
  s3_endpoint, s3_storage, async_runner, monkeypatch
):
  async def run():
    async with AsyncSession() as session, aiohttp.ClientSession() as http:
      repository = StorageRepository(session)
      pointer = await s3_storage.create_content(b"original", repository)
      async with http.head(f"{s3_endpoint}/{pointer}") as response:
        assert response.status == 200
        old_etag = response.headers["ETag"]

      assert await s3_storage.update_content(pointer, b"newer", repository)
      monkeypatch.setattr(s3_storage, "_update_condition", lambda response: old_etag)
      assert not await s3_storage.update_content(pointer, b"stale write", repository)
      assert await s3_storage.read_content(pointer, repository) == b"newer"

  async_runner.run(run())
