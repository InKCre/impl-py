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


@pytest.mark.parametrize(
  ("names", "expected"),
  [
    (("statement.txt",), "application/zip"),
    (
      ("[Content_Types].xml", "word/document.xml", "xl/workbook.xml"),
      "application/zip",
    ),
    (
      ("[Content_Types].xml", "word/document.xml"),
      "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    (
      ("[Content_Types].xml", "xl/workbook.xml"),
      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    (
      ("[Content_Types].xml", "ppt/presentation.xml"),
      "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
  ],
)
def test_zip_signature_is_classified_by_container_directory(names, expected):
  from io import BytesIO
  from zipfile import ZipFile

  from inkcre_core.business.info_base.resolver.inspection import detect_media_type

  output = BytesIO()
  with ZipFile(output, "w") as archive:
    for name in names:
      archive.writestr(name, "fixture")
  assert detect_media_type(output.getvalue()) == expected


def test_encrypted_zip_signature_does_not_require_decryption():
  from io import BytesIO

  from pyzipper import AESZipFile, WZ_AES, ZIP_DEFLATED

  from inkcre_core.business.info_base.resolver.inspection import detect_media_type

  output = BytesIO()
  with AESZipFile(output, "w", compression=ZIP_DEFLATED, encryption=WZ_AES) as archive:
    archive.setpassword(b"synthetic-password")
    archive.writestr("statement.txt", "合成记录")
  assert detect_media_type(output.getvalue()) == "application/zip"


@pytest.mark.database
def test_persisted_zip_is_redetected_despite_legacy_word_metadata(async_runner):
  from io import BytesIO
  from pyzipper import AESZipFile, WZ_AES, ZIP_DEFLATED

  from app.business.sink.mcp import _read_batch
  from app.business.sink.projection import BlockRead
  from extensions.mail.resolver import MIME_PART_RESOLVER
  from extensions.mail.schema import CanonicalMimePart
  from inkcre_core.business.info_base.files import read_file, store_file
  from inkcre_core.business.info_base.resolver import ResolverManager
  from inkcre_core.business.info_base.resolver.file import FileSolvedContent
  from inkcre_core.persistence.info_base.uow import graph_uow
  from inkcre_core.schemas.info_base.block import BlockForm

  output = BytesIO()
  with AESZipFile(output, "w", compression=ZIP_DEFLATED, encryption=WZ_AES) as archive:
    archive.setpassword(b"synthetic-password")
    archive.writestr("statement.txt", "合成记录")
  raw = output.getvalue()
  legacy_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

  async def exercise():
    async with graph_uow() as graph:
      block = await store_file(graph, raw, "statement.zip", legacy_type)
      attachment = await graph.blocks.create(
        BlockForm(
          resolver=MIME_PART_RESOLVER,
          content=CanonicalMimePart(
            media_type="application/octet-stream", filename="statement.zip"
          ).model_dump_json(),
        )
      )
      assert block.id is not None and attachment.id is not None
      await graph.relations.create(attachment.id, block.id, "content")
    assert block.id is not None and attachment.id is not None
    resolver = ResolverManager.get(block)
    # Simulate the old signature-only result cached on an existing Resolver.
    resolver.set_solved_content(
      FileSolvedContent(content=raw, byte_size=len(raw), detected_media_type=legacy_type)
    )
    assert (await resolver.get_solved_content()).detected_media_type == legacy_type
    assert (
      await resolver.get_solved_content(refresh=True)
    ).detected_media_type == "application/zip"

    result = await _read_batch(
      (BlockRead(block.id, "solved"), BlockRead(attachment.id, "solved"))
    )
    assert result.structured_content is not None
    file, mail = result.structured_content["results"]
    part = mail["content"]["content"]
    assert part["block"]["id"] == block.id
    assert part["solved_content"]["detected_media_type"] == "application/zip"
    assert file["block"] == block.id
    assert file["resolver"] == "core.file.v1"
    assert file["content"]["detected_media_type"] == "application/zip"
    assert file["file_metadata"]["media_type"] == legacy_type
    async with graph_uow() as graph:
      persisted = await graph.blocks.get(block.id)
      assert persisted is not None
      assert persisted.content == block.content
      assert await read_file(graph, persisted) == raw

  async_runner.run(exercise())


@pytest.mark.database
def test_extracted_text_is_available_inline_through_resolver_reads(async_runner):
  from app.business.sink.contracts import ResolverMethodCall
  from app.business.sink.mcp import _read_batch
  from inkcre_core.business.info_base.files import ZipMember, store_members
  from inkcre_core.persistence.info_base.uow import graph_uow

  text = "账户,流水\r\n" + "合成,100\n" * 2000 + "合计,200000"
  utf16 = "一\r\n二\r\n"

  async def exercise():
    async with graph_uow() as graph:
      files = await store_members(
        graph,
        [
          ZipMember("large.txt", text.encode()),
          ZipMember("utf16.txt", utf16.encode("utf-16")),
          ZipMember("binary.bin", b"\x00\xff"),
        ],
      )

    async def call(block, method, **arguments):
      assert block.id is not None
      result = await _read_batch(
        (ResolverMethodCall(block=block.id, method=method, arguments=arguments),)
      )
      assert result.structured_content is not None
      return result.structured_content["results"][0]

    first = (await call(files[0], "get_text_page"))["result"]
    rest = (await call(files[0], "get_text_page", offset=first["next_offset"]))["result"]
    assert first["encoding"] == rest["encoding"] == "utf-8"
    assert first["total_lines"] == rest["total_lines"] == 2002
    assert first["text"] + rest["text"] == text
    assert rest["next_offset"] is None
    second = (await call(files[1], "get_text_page"))["result"]
    assert second == {
      "text": utf16,
      "encoding": "utf-16",
      "total_lines": 2,
      "next_offset": None,
    }
    assert (await call(files[1], "get_text"))["result"] == utf16
    assert (await call(files[2], "get_text_page"))["error"]["code"] == "unavailable"

  async_runner.run(exercise())
