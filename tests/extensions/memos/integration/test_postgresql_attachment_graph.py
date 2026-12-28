"""Opt-in proof against the declared PostgreSQL development contract."""

import base64
import datetime
from pathlib import Path
from uuid import UUID

from aiohttp import web

from tests.database import read_block, read_relations, seed_block, seed_relation


import pytest
import sqlalchemy
from sqlalchemy import event
import sqlmodel

from inkcre_core.business.info_base.storage import StorageManager, main as storage_manager
from inkcre_core.business.info_base.storage.postgresql import PostgreSQLBlobPointer
from tests.database import TestSession
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.info_base.storage import StorageBlobModel, StorageModel
from extensions.memos import Extension
from extensions.memos.family import (
  AttachmentApplicationService,
  AttachmentOwnershipError,
  SolvedAttachment,
  CanonicalAttachment,
  CanonicalMemo,
  CanonicalMemoPatch,
  MemoApplicationService,
  MemoVisibility,
)
from extensions.memos.family.graph import ATTACHMENT_RESOLVER, MEMO_RESOLVER
from tests.extensions.runtime_support import publish_extension


pytestmark = pytest.mark.database

SEMANTIC_ASSETS = Path(__file__).parents[3] / "assets" / "semantic-content"
PAT = "memos_pat_" + "A" * 32


@pytest.fixture(scope="module", autouse=True)
def _generated_semantic_content_assets(semantic_content_assets: Path) -> None:
  assert semantic_content_assets == SEMANTIC_ASSETS


def _cleanup(tracked_block_ids: set[int], tracked_blob_ids: set[UUID]) -> None:
  with TestSession() as db_session:
    relations = sqlmodel.select(RelationModel).where(
      sqlalchemy.or_(
        sqlmodel.col(RelationModel.from_).in_(tracked_block_ids),
        sqlmodel.col(RelationModel.to_).in_(tracked_block_ids),
      )
    )
    blocks = sqlmodel.select(BlockModel).where(
      sqlmodel.col(BlockModel.id).in_(tracked_block_ids)
    )
    blobs = sqlmodel.select(StorageBlobModel).where(
      sqlmodel.col(StorageBlobModel.id).in_(tracked_blob_ids)
    )
    for query in (relations, blocks, blobs):
      for row in db_session.exec(query):
        db_session.delete(row)
    db_session.commit()


async def _png(name: str, memo_id: int | None = None) -> SolvedAttachment:
  return await AttachmentApplicationService.create(
    filename=f"{name}.png", media_type="image/png", content=name.encode(), memo_id=memo_id
  )


def _track_attachment(
  solved: SolvedAttachment, tracked_block_ids: set[int], tracked_blob_ids: set[UUID]
) -> UUID:
  tracked_block_ids.update((solved.block_id, solved.content_block_id))
  with TestSession() as db_session:
    content_block = read_block(solved.content_block_id, db_session)
    assert content_block is not None
    pointer = PostgreSQLBlobPointer.model_validate_json(content_block.storage_pointer)
  tracked_blob_ids.add(pointer.blob_id)
  return pointer.blob_id


def _seed_legacy_attachment(
  filename: str, data: bytes, tracked_block_ids: set[int], tracked_blob_ids: set[UUID]
) -> tuple[int, int]:
  metadata = CanonicalAttachment(
    filename=filename,
    media_type="image/png",
    size=len(data),
    created_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
  )
  with TestSession() as session, session.begin():
    blob = StorageBlobModel(data=data)
    session.add(blob)
    tracked_blob_ids.add(blob.id)
    content = seed_block(
      BlockForm(
        resolver="core.image.v1",
        storage=-4,
        content=PostgreSQLBlobPointer(blob_id=blob.id).model_dump_json(),
      ),
      session,
    )
    attachment = seed_block(
      BlockForm(resolver=ATTACHMENT_RESOLVER, content=metadata.to_block_content()), session
    )
    assert attachment.id is not None and content.id is not None
    tracked_block_ids.update((attachment.id, content.id))
    seed_relation(attachment.id, content.id, "content", session)
  return attachment.id, content.id


@pytest.fixture
def memo_client():
  from app.engine import ASYNC_DB_ENGINE

  published = publish_extension(
    Extension,
    {"personal_access_token": PAT},
    raise_server_exceptions=False,
    persist_config=True,
  )
  with published.client as client:
    try:
      yield client
    finally:
      assert client.portal is not None
      client.portal.call(ASYNC_DB_ENGINE.dispose)
      published.unpublish()


def _save_memos_config(**config):
  with TestSession() as session:
    installed = session.get(ExtensionModel, "inkcre/memos")
    assert installed is not None
    installed.config = config
    session.add(installed)
    session.commit()


def test_moememos_update_mask_without_location_data(memo_client):
  headers = {"Authorization": f"Bearer {PAT}"}
  created = memo_client.post(
    "/memos/api/v1/memos", headers=headers, json={"content": "draft"}
  )
  assert created.status_code == 200, created.text
  path = f"/memos/api/v1/{created.json()['name']}"
  mask = "content,visibility,state,pinned,update_time,attachments,location"
  try:
    response = memo_client.patch(
      path,
      headers=headers,
      params={"updateMask": mask},
      json={
        "content": "edited",
        "visibility": "PRIVATE",
        "state": "NORMAL",
        "pinned": True,
        "updateTime": "2026-12-16T08:52:44Z",
        "attachments": [],
      },
    )
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "edited"
    assert response.json()["pinned"] is True
    assert response.json()["updateTime"] == "2026-12-16T08:52:44Z"

    for invalid_mask, payload in (
      ("location", {}),
      ("content,unknown", {"content": "unexpected"}),
      (mask, {"content": "lost", "location": {"latitude": 1, "longitude": 2}}),
    ):
      rejected = memo_client.patch(
        path, headers=headers, params={"updateMask": invalid_mask}, json=payload
      )
      assert rejected.status_code == 400, rejected.text
    listed = memo_client.get(
      "/memos/api/v1/memos", headers=headers, params={"filter": 'creator == "users/inkcre"'}
    )
    saved = next(
      item for item in listed.json()["memos"] if item["name"] == created.json()["name"]
    )
    assert saved["content"] == "edited"
  finally:
    memo_client.delete(path, headers=headers)


def test_saved_pat_replacement_and_revocation_apply_without_restart(memo_client):
  """An admitted Peer can edit config without invoking the running Host."""
  old_token = PAT
  new_token = "memos_pat_" + "B" * 32

  def authenticate(token: str):
    return memo_client.get(
      "/memos/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )

  assert authenticate(old_token).status_code == 200
  _save_memos_config(personal_access_token=new_token)
  assert authenticate(old_token).status_code == 401
  assert authenticate(new_token).status_code == 200
  _save_memos_config(personal_access_token=None)
  assert authenticate(new_token).status_code == 401
  assert memo_client.get("/memos/api/v1/instance/profile").status_code == 200


@pytest.fixture
def webdav_attachment_storage(memo_client):
  """Use the real WebDAV driver against a disposable loopback collection."""
  assert memo_client.portal is not None
  memo_client.portal.call(StorageManager.setup_builtin_storages_async)
  objects: dict[str, bytes] = {}
  failures: set[str] = set()

  async def handle(request: web.Request) -> web.Response:
    key = request.match_info["key"]
    if request.method in failures:
      failures.remove(request.method)
      return web.Response(status=503)
    if request.method == "PUT":
      objects[key] = await request.read()
      return web.Response(status=201)
    if key not in objects:
      return web.Response(status=404)
    if request.method == "GET":
      return web.Response(body=objects[key])
    del objects[key]
    return web.Response(status=204)

  async def start():
    app = web.Application()
    app.router.add_route("*", "/objects/{key}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, runner.addresses[0][1]

  runner, port = memo_client.portal.call(start)
  with TestSession() as session:
    storage = StorageModel(
      type="webdav",
      config={
        "endpoint": f"http://127.0.0.1:{port}/objects",
        "username": "fixture",
        "password": "fixture",
      },
    )
    session.add(storage)
    session.commit()
    storage_id = storage.id
    assert storage_id is not None
  try:
    yield storage_id, objects, failures
  finally:
    memo_client.portal.call(runner.cleanup)
    with TestSession() as session:
      storage = session.get(StorageModel, storage_id)
      assert storage is not None
      session.delete(storage)
      session.commit()


def _upload(client, filename, content, *, memo=None):
  payload = {
    "filename": filename,
    "type": "image/png",
    "content": base64.b64encode(content).decode("ascii"),
  }
  if memo is not None:
    payload["memo"] = memo
  return client.post(
    "/memos/api/v1/attachments",
    headers={"Authorization": f"Bearer {PAT}"},
    json=payload,
  )


def _attachment_content(name, tracked_block_ids):
  attachment_id = int(name.removeprefix("attachments/"))
  tracked_block_ids.add(attachment_id)
  with TestSession() as session:
    assert not read_relations(
      attachment_id, include_in=False, content="content", db_session=session
    )
    content = read_block(attachment_id, session)
    assert content is not None and content.file_metadata is not None
    assert content.file_metadata.origin == "inkcre/memos"
    return content


def test_new_storage_applies_to_upload_only_and_survives_memo_lifecycle(
  memo_client, webdav_attachment_storage
):
  storage_id, objects, _ = webdav_attachment_storage
  headers = {"Authorization": f"Bearer {PAT}"}
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()
  try:
    previous = _upload(memo_client, "previous.png", b"PostgreSQL")
    assert previous.status_code == 200
    previous_name = previous.json()["name"]
    previous_block = _attachment_content(previous_name, tracked_block_ids)
    assert previous_block.storage == -4
    tracked_blob_ids.add(
      PostgreSQLBlobPointer.model_validate_json(previous_block.storage_pointer).blob_id
    )

    for unavailable_id in (-1, 2**31 - 1):
      _save_memos_config(personal_access_token=PAT, attachment_storage_id=unavailable_id)
      assert _upload(memo_client, "rejected.png", b"reject").status_code == 409
    listed = memo_client.get("/memos/api/v1/attachments", headers=headers)
    assert listed.status_code == 200
    assert all(item["filename"] != "rejected.png" for item in listed.json()["attachments"])

    _save_memos_config(personal_access_token=PAT, attachment_storage_id=storage_id)
    image_bytes = (SEMANTIC_ASSETS / "image.png").read_bytes()
    upload = _upload(memo_client, "external.png", image_bytes)
    assert upload.status_code == 200, upload.text
    attachment = upload.json()
    assert "memo" not in attachment
    content_block = _attachment_content(attachment["name"], tracked_block_ids)
    assert content_block.storage == storage_id
    assert objects == {content_block.storage_pointer: image_bytes}

    response = memo_client.post(
      "/memos/api/v1/memos",
      headers=headers,
      json={"content": "External attachment", "attachments": [attachment]},
    )
    assert response.status_code == 200, response.text
    memo = response.json()
    memo_name = memo["name"]
    tracked_block_ids.add(int(memo_name.removeprefix("memos/")))
    assert [item["name"] for item in memo["attachments"]] == [attachment["name"]]
    repeated = memo_client.patch(
      f"/memos/api/v1/{memo_name}",
      headers=headers,
      json={"attachments": [attachment]},
    )
    assert repeated.status_code == 200
    assert [item["name"] for item in repeated.json()["attachments"]] == [attachment["name"]]
    assert objects == {content_block.storage_pointer: image_bytes}

    new_pat = "memos_pat_" + "B" * 32
    _save_memos_config(personal_access_token=new_pat, attachment_storage_id=None)
    headers = {"Authorization": f"Bearer {new_pat}"}
    assert memo_client.get("/memos/api/v1/auth/me", headers=headers).status_code == 200
    reread = memo_client.get(
      "/memos/api/v1/memos",
      headers=headers,
      params={"filter": 'creator == "users/inkcre"'},
    )
    assert reread.status_code == 200
    reread_memo = next(item for item in reread.json()["memos"] if item["name"] == memo_name)
    assert [item["name"] for item in reread_memo["attachments"]] == [attachment["name"]]
    external_url = f"/memos/file/{attachment['name']}/external.png"
    external = memo_client.get(external_url, headers=headers)
    assert external.status_code == 200
    assert external.content == image_bytes
    assert external.headers["Content-Type"] == "image/png"
    previous_download = memo_client.get(
      f"/memos/file/{previous_name}/previous.png", headers=headers
    )
    assert previous_download.status_code == 200
    assert previous_download.content == b"PostgreSQL"

    assert (
      memo_client.delete(f"/memos/api/v1/{memo_name}", headers=headers).status_code == 200
    )
    assert memo_client.get(external_url, headers=headers).status_code == 404
    assert objects == {}
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_attachment_protocol_mixes_direct_and_legacy_ids_and_excludes_other_origins(
  memo_client,
):
  assert memo_client.portal is not None
  memo_client.portal.call(StorageManager.setup_builtin_storages_async)
  headers = {"Authorization": f"Bearer {PAT}"}
  tracked_block_ids: set[int] = set()
  tracked_blob_ids: set[UUID] = set()
  try:
    legacy_id, target_id = _seed_legacy_attachment(
      "legacy.png", b"legacy", tracked_block_ids, tracked_blob_ids
    )
    legacy_name = f"attachments/{legacy_id}"
    direct = _upload(memo_client, "direct.png", b"direct")
    assert direct.status_code == 200, direct.text
    direct_name = direct.json()["name"]
    content = _attachment_content(direct_name, tracked_block_ids)
    tracked_blob_ids.add(
      PostgreSQLBlobPointer.model_validate_json(content.storage_pointer).blob_id
    )

    with TestSession() as session, session.begin():
      foreign_blob = StorageBlobModel(data=b"foreign")
      session.add(foreign_blob)
      tracked_blob_ids.add(foreign_blob.id)
      foreign = seed_block(
        BlockForm(
          resolver="core.image.v1",
          storage=-4,
          content=FileMetadata(
            filename="foreign.png", media_type="image/png", origin="inkcre/memos-other"
          ).wrap(PostgreSQLBlobPointer(blob_id=foreign_blob.id).model_dump_json()),
        ),
        session,
      )
      assert foreign.id is not None
      tracked_block_ids.add(foreign.id)
    foreign_name = f"attachments/{foreign.id}"

    listed = memo_client.get("/memos/api/v1/attachments", headers=headers)
    assert listed.status_code == 200, listed.text
    attachments = {item["name"]: item for item in listed.json()["attachments"]}
    assert {legacy_name, direct_name} <= attachments.keys()
    assert foreign_name not in attachments

    created = memo_client.post(
      "/memos/api/v1/memos",
      headers=headers,
      json={"content": "Mixed attachments", "attachments": [{"name": foreign_name}]},
    )
    assert created.status_code == 404
    created = memo_client.post(
      "/memos/api/v1/memos",
      headers=headers,
      json={
        "content": "Mixed attachments",
        "attachments": [{"name": legacy_name}, {"name": direct_name}],
      },
    )
    assert created.status_code == 200, created.text
    memo_name = created.json()["name"]
    tracked_block_ids.add(int(memo_name.removeprefix("memos/")))
    reread = memo_client.get(
      "/memos/api/v1/memos", headers=headers, params={"filter": 'creator == "users/inkcre"'}
    )
    assert reread.status_code == 200, reread.text
    memo = next(item for item in reread.json()["memos"] if item["name"] == memo_name)
    assert [item["name"] for item in memo["attachments"]] == [legacy_name, direct_name]
    for name, filename, data in (
      (legacy_name, "legacy.png", b"legacy"),
      (direct_name, "direct.png", b"direct"),
    ):
      download = memo_client.get(f"/memos/file/{name}/{filename}", headers=headers)
      assert (download.status_code, download.content) == (200, data)
      assert memo_client.delete(f"/memos/api/v1/{name}", headers=headers).status_code == 200
      assert (
        memo_client.get(f"/memos/file/{name}/{filename}", headers=headers).status_code
        == 404
      )

    assert (
      memo_client.get(
        f"/memos/file/{foreign_name}/foreign.png", headers=headers
      ).status_code
      == 404
    )
    assert (
      memo_client.delete(f"/memos/api/v1/{foreign_name}", headers=headers).status_code
      == 404
    )
    with TestSession() as session:
      assert read_block(target_id, session) is None
      assert read_block(foreign.id, session) is not None
      assert session.get(StorageBlobModel, foreign_blob.id) is not None
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


@pytest.mark.parametrize("removal", ("direct", "detach"))
def test_external_attachment_failures_allow_upload_and_delete_retry(
  memo_client, webdav_attachment_storage, removal
):
  storage_id, objects, failures = webdav_attachment_storage
  headers = {"Authorization": f"Bearer {PAT}"}
  _save_memos_config(personal_access_token=PAT, attachment_storage_id=storage_id)
  tracked_block_ids: set[int] = set()
  try:
    failures.add("PUT")
    assert _upload(memo_client, "retry.png", b"retry").status_code == 500
    unknown_memo = _upload(memo_client, "retry.png", b"retry", memo="memos/2147483647")
    assert unknown_memo.status_code == 404
    assert objects == {}

    upload = _upload(memo_client, "retry.png", b"retry")
    assert upload.status_code == 200, upload.text
    name = upload.json()["name"]
    content_block = _attachment_content(name, tracked_block_ids)
    assert objects == {content_block.storage_pointer: b"retry"}
    assert [
      item["name"]
      for item in memo_client.get("/memos/api/v1/attachments", headers=headers).json()[
        "attachments"
      ]
      if item["filename"] == "retry.png"
    ] == [name]

    url = f"/memos/api/v1/{name}"
    if removal == "direct":
      failures.add("DELETE")
      assert memo_client.delete(url, headers=headers).status_code == 500
    else:
      created = memo_client.post(
        "/memos/api/v1/memos",
        headers=headers,
        json={"content": "Detach before cleanup", "attachments": [upload.json()]},
      )
      assert created.status_code == 200, created.text
      memo_name = created.json()["name"]
      tracked_block_ids.add(int(memo_name.removeprefix("memos/")))
      failures.add("DELETE")
      detached = memo_client.patch(
        f"/memos/api/v1/{memo_name}", headers=headers, json={"attachments": []}
      )
      assert detached.status_code == 200, detached.text
      assert detached.json()["attachments"] == []
    downloaded = memo_client.get(f"/memos/file/{name}/retry.png", headers=headers)
    assert downloaded.status_code == 200
    assert downloaded.content == b"retry"
    assert memo_client.delete(url, headers=headers).status_code == 200
    assert memo_client.delete(url, headers=headers).status_code == 404
    assert objects == {}
  finally:
    _cleanup(tracked_block_ids, set())


def test_attachment_pool_persists_members_and_reads_after_membership_changes(
  memo_client, webdav_attachment_storage, monkeypatch
):
  webdav_id, objects, _ = webdav_attachment_storage
  with TestSession() as session:
    pool = StorageModel(type="writable_pool", config={"storage_ids": [-4, webdav_id]})
    session.add(pool)
    session.commit()
    pool_id = pool.id
    assert pool_id is not None
  members = iter((-4, webdav_id, webdav_id))
  monkeypatch.setattr(storage_manager, "choice", lambda _: next(members))
  _save_memos_config(personal_access_token=PAT, attachment_storage_id=pool_id)
  headers = {"Authorization": f"Bearer {PAT}"}
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()
  attachments = []
  try:
    for member_id, filename, data in (
      (-4, "database.png", b"stored in PostgreSQL"),
      (webdav_id, "remote.png", b"stored in WebDAV"),
    ):
      upload = _upload(memo_client, filename, data)
      assert upload.status_code == 200, upload.text
      name = upload.json()["name"]
      attachments.append((name, filename, data))
      content = _attachment_content(name, tracked_block_ids)
      assert content.storage == member_id
      if member_id == -4:
        tracked_blob_ids.add(
          PostgreSQLBlobPointer.model_validate_json(content.storage_pointer).blob_id
        )
      else:
        assert objects == {content.storage_pointer: data}
    remaining_objects = dict(objects)
    rejected = _upload(memo_client, "missing.png", b"temporary", memo="memos/2147483647")
    assert rejected.status_code == 404
    assert objects == remaining_objects

    with TestSession() as session:
      pool = session.get_one(StorageModel, pool_id)
      pool.config = {"storage_ids": [-4]}
      session.commit()
    for name, filename, data in attachments:
      download = memo_client.get(f"/memos/file/{name}/{filename}", headers=headers)
      assert download.status_code == 200
      assert download.content == data
      assert memo_client.delete(f"/memos/api/v1/{name}", headers=headers).status_code == 200
    assert objects == {}
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)
    with TestSession() as session:
      session.delete(session.get_one(StorageModel, pool_id))
      session.commit()


def test_connection_address_preserves_public_prefix_and_requires_peer_auth(memo_client):
  from inkcre_core.business.peer import PeerManager
  from app.middleware import create_peer_jwt
  from inkcre_core.schemas.peer import PeerModel
  from app.settings import settings

  client = memo_client
  assert client.portal is not None
  client.portal.call(PeerManager.register_self)
  with TestSession() as session:
    peer = session.get(PeerModel, settings.peer_id)
    assert peer is not None
    peer.config = {"http_public_base_url": "https://example.test/inkcre/"}
    session.add(peer)
    session.commit()

  assert client.get("/memos/connection").status_code == 401
  assert (
    client.get(
      "/memos/connection",
      headers={"Authorization": "Bearer memos_pat_" + "A" * 32},
    ).status_code
    == 401
  )
  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  response = client.get("/memos/connection", headers=headers)
  assert response.status_code == 200
  assert response.json() == {"server_url": "https://example.test/inkcre/memos"}

  with TestSession() as session:
    peer = session.get(PeerModel, settings.peer_id)
    assert peer is not None
    peer.config = {}
    session.add(peer)
    session.commit()
  assert client.get("/memos/connection", headers=headers).status_code == 409


@pytest.mark.parametrize(
  ("filename", "media_type", "resolver_id"),
  (
    ("image.png", "image/png", "core.image.v1"),
    ("audio.wav", "audio/wav", "core.audio.v1"),
    ("video.mp4", "video/mp4", "core.video.v1"),
    ("document.pdf", "application/pdf", "core.pdf.v1"),
    ("book.epub", "application/epub+zip", "core.epub.v1"),
    ("archive.zip", "application/zip", "core.zip.v1"),
    ("unknown.bin", "application/x-inkcre-unknown", "core.file.v1"),
  ),
)
def test_memos_declared_media_type_selects_exact_semantic_content(
  async_runner,
  filename,
  media_type,
  resolver_id,
):
  Extension._init_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()

  try:
    solved = async_runner.run(
      AttachmentApplicationService.create(
        filename=filename,
        media_type=media_type,
        content=(SEMANTIC_ASSETS / filename).read_bytes(),
      )
    )
    _track_attachment(solved, tracked_block_ids, tracked_blob_ids)
    with TestSession() as db_session:
      assert solved.block_id == solved.content_block_id
      semantic = read_block(solved.block_id, db_session)
      assert semantic is not None
      assert semantic.resolver == resolver_id
      assert semantic.storage == -4
      assert semantic.file_metadata == FileMetadata(
        filename=filename,
        media_type=media_type,
        size=len((SEMANTIC_ASSETS / filename).read_bytes()),
        created_at=solved.canonical.created_at,
        origin="inkcre/memos",
      )
      assert not read_relations(solved.block_id, db_session=db_session)
    assert async_runner.run(
      AttachmentApplicationService.download(solved.block_id, filename)
    ) == (media_type, (SEMANTIC_ASSETS / filename).read_bytes())
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_orphan_attach_reorder_download_and_owned_removal_round_trip(
  async_runner, application_core_scope
):
  Extension._init_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()

  try:
    first = async_runner.run(_png("first"))
    second = async_runner.run(_png("second"))
    first_blob_id = _track_attachment(first, tracked_block_ids, tracked_blob_ids)
    second_blob_id = _track_attachment(second, tracked_block_ids, tracked_blob_ids)

    memo = async_runner.run(
      MemoApplicationService.create(
        CanonicalMemo(
          body="attachment proof",
          created_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
          updated_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
        ),
        attachment_ids=(first.block_id, second.block_id),
      )
    )
    tracked_block_ids.add(memo.block_id)
    assert memo.attachment_ids == (first.block_id, second.block_id)
    assert async_runner.run(
      AttachmentApplicationService.download(first.block_id, "first.png")
    ) == ("image/png", b"first")

    reordered = async_runner.run(
      MemoApplicationService.update(
        memo.block_id,
        CanonicalMemoPatch(body="attachment proof updated"),
        attachment_ids=(second.block_id, first.block_id),
      )
    )
    assert reordered.attachment_ids == (second.block_id, first.block_id)

    reads: list[str] = []

    def count_reads(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
      if sql.lstrip().upper().startswith(("SELECT ", "WITH ")):
        reads.append(sql)

    engine = application_core_scope.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count_reads)
    try:
      page = async_runner.run(
        MemoApplicationService.list_top_level(archived=False, limit=50)
      )
    finally:
      event.remove(engine, "before_cursor_execute", count_reads)
    assert reordered in page.memos
    assert 0 < len(reads) <= 5

    third = async_runner.run(_png("third", memo.block_id))
    third_blob_id = _track_attachment(third, tracked_block_ids, tracked_blob_ids)
    assert third.owner_memo_id == memo.block_id
    async_runner.run(AttachmentApplicationService.delete(first.block_id))
    page = async_runner.run(MemoApplicationService.list_top_level(archived=False, limit=50))
    remaining = next(item for item in page.memos if item.block_id == memo.block_id)
    assert remaining.attachment_ids == (second.block_id, third.block_id)

    reduced = async_runner.run(
      MemoApplicationService.update(
        memo.block_id,
        None,
        attachment_ids=(second.block_id,),
      )
    )
    assert reduced.attachment_ids == (second.block_id,)

    with TestSession() as db_session:
      assert read_block(first.block_id, db_session) is None
      assert db_session.get(StorageBlobModel, first_blob_id) is None
      assert read_block(third.block_id, db_session) is None
      assert db_session.get(StorageBlobModel, third_blob_id) is None
      remaining_relations = tuple(
        db_session.exec(
          sqlmodel.select(RelationModel).where(
            RelationModel.from_ == memo.block_id,
            RelationModel.content.like(  # pyrefly: ignore[missing-attribute]
              "attachment:%"
            ),
          )
        ).all()
      )
      assert [(relation.content, relation.to_) for relation in remaining_relations] == [
        ("attachment:0", second.block_id)
      ]

    async_runner.run(AttachmentApplicationService.delete(second.block_id))
    with TestSession() as db_session:
      assert read_block(second.block_id, db_session) is None
      assert db_session.get(StorageBlobModel, second_blob_id) is None
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_top_level_cursor_includes_legacy_rows_and_validates_off_page_data(async_runner):
  Extension._init_resolvers()
  ids: set[int] = set()

  def add(content: str) -> int:
    block = seed_block(BlockForm(resolver=MEMO_RESOLVER, content=content))
    assert block.id is not None
    ids.add(block.id)
    return block.id

  try:
    when = datetime.datetime(2099, 1, 1, tzinfo=datetime.UTC)
    raw = CanonicalMemo(body="memo", created_at=when, updated_at=None).to_block_content()
    outside_page = add(raw)
    add(raw)  # The SQL page includes one extra candidate for the next cursor.
    earlier = add(raw)
    later = add(raw)
    legacy = add(
      '{"body":"old","created_at":"2099-01-01T08:00:00+08:00","updated_at":null}'
    )
    loaded: list[int | None] = []

    def record_load(block: BlockModel, _context: object) -> None:
      loaded.append(block.id)

    event.listen(BlockModel, "load", record_load)
    try:
      first = async_runner.run(
        MemoApplicationService.list_top_level(archived=False, limit=2)
      )
    finally:
      event.remove(BlockModel, "load", record_load)
    assert legacy in loaded and outside_page not in loaded
    assert [memo.block_id for memo in first.memos] == [legacy, later]
    assert first.next_cursor is not None
    second = async_runner.run(
      MemoApplicationService.list_top_level(
        archived=False, limit=1, after=first.next_cursor
      )
    )
    assert second.memos[0].block_id == earlier
    add('{"body":7,"created_at":null,"updated_at":null,"archived":true}')
    with pytest.raises(ValueError, match="body"):
      async_runner.run(MemoApplicationService.list_top_level(archived=False, limit=1))
  finally:
    _cleanup(ids, set())


def test_comment_visibility_and_owned_delete_preserve_shared_reference_targets(
  async_runner,
):
  Extension._init_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()

  def canonical(body: str, visibility=MemoVisibility.PRIVATE):
    return CanonicalMemo(
      body=body,
      created_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
      updated_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
      visibility=visibility,
    )

  try:
    exclusive = async_runner.run(_png("exclusive"))
    shared = async_runner.run(_png("shared"))
    comment_owned = async_runner.run(_png("comment"))
    exclusive_blob_id = _track_attachment(exclusive, tracked_block_ids, tracked_blob_ids)
    shared_blob_id = _track_attachment(shared, tracked_block_ids, tracked_blob_ids)
    comment_blob_id = _track_attachment(comment_owned, tracked_block_ids, tracked_blob_ids)

    target = async_runner.run(MemoApplicationService.create(canonical("target")))
    tracked_block_ids.add(target.block_id)
    parent = async_runner.run(
      MemoApplicationService.create(
        canonical("parent", MemoVisibility.PROTECTED),
        attachment_ids=(exclusive.block_id, shared.block_id),
      )
    )
    tracked_block_ids.add(parent.block_id)

    comment = async_runner.run(
      MemoApplicationService.create_comment(
        parent.block_id,
        canonical("comment", MemoVisibility.PUBLIC),
        attachment_ids=(comment_owned.block_id,),
      )
    )
    tracked_block_ids.add(comment.block_id)
    assert comment.parent_id == parent.block_id
    assert comment.canonical.visibility is MemoVisibility.PROTECTED

    nested = async_runner.run(
      MemoApplicationService.create_comment(
        comment.block_id,
        canonical("nested"),
      )
    )
    tracked_block_ids.add(nested.block_id)
    sibling = async_runner.run(
      MemoApplicationService.create_comment(
        parent.block_id,
        canonical("sibling"),
      )
    )
    tracked_block_ids.add(sibling.block_id)

    updated = async_runner.run(
      MemoApplicationService.update(
        comment.block_id,
        CanonicalMemoPatch(
          body="comment updated",
          visibility=MemoVisibility.PUBLIC,
        ),
      )
    )
    assert updated.canonical.body == "comment updated"
    assert updated.canonical.visibility is MemoVisibility.PROTECTED

    page = async_runner.run(MemoApplicationService.list_comments(parent.block_id, limit=10))
    assert page.total_size == 2
    assert {item.block_id for item in page.comments} == {
      comment.block_id,
      sibling.block_id,
    }
    assert all(item.parent_id == parent.block_id for item in page.comments)
    empty = async_runner.run(
      MemoApplicationService.list_comments(
        parent.block_id, limit=1, after_block_id=comment.block_id
      )
    )
    assert empty.comments == () and empty.total_size == 2 and empty.next_block_id is None

    seed_relation(sibling.block_id, shared.block_id, "attachment:0")
    with pytest.raises(AttachmentOwnershipError, match="multiple memo owners"):
      async_runner.run(AttachmentApplicationService.delete(shared.block_id))
    async_runner.run(
      MemoApplicationService.update(sibling.block_id, None, attachment_ids=())
    )
    assert (
      async_runner.run(
        AttachmentApplicationService.download(shared.block_id, "shared.png")
      )[1]
      == b"shared"
    )

    async_runner.run(MemoApplicationService.delete(sibling.block_id))
    with TestSession() as db_session:
      assert read_block(sibling.block_id, db_session) is None
      assert read_block(parent.block_id, db_session) is not None

    with TestSession() as db_session:
      seed_relation(
        parent.block_id,
        target.block_id,
        "reference",
        db_session,
      )
      seed_relation(
        target.block_id,
        shared.block_id,
        "attachment:0",
        db_session,
      )
      db_session.commit()

    async_runner.run(MemoApplicationService.delete(parent.block_id))
    with TestSession() as db_session:
      assert read_block(parent.block_id, db_session) is None
      assert read_block(comment.block_id, db_session) is None
      assert read_block(nested.block_id, db_session) is None
      assert read_block(exclusive.block_id, db_session) is None
      assert read_block(comment_owned.block_id, db_session) is None
      assert db_session.get(StorageBlobModel, exclusive_blob_id) is None
      assert db_session.get(StorageBlobModel, comment_blob_id) is None

      assert read_block(target.block_id, db_session) is not None
      assert read_block(shared.block_id, db_session) is not None
      assert db_session.get(StorageBlobModel, shared_blob_id) is not None
      surviving_owner = read_relations(
        target.block_id,
        include_in=False,
        include_out=True,
        content="attachment:0",
        db_session=db_session,
      )
      assert [(item.from_, item.to_) for item in surviving_owner] == [
        (target.block_id, shared.block_id)
      ]
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_generic_reference_preserves_direct_attachment_when_detached(async_runner):
  Extension._init_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  tracked_block_ids: set[int] = set()
  tracked_blob_ids: set[UUID] = set()
  try:
    attachment = async_runner.run(_png("referenced"))
    blob_id = _track_attachment(attachment, tracked_block_ids, tracked_blob_ids)
    memo = async_runner.run(
      MemoApplicationService.create(
        CanonicalMemo(body="Owner", created_at=None, updated_at=None),
        attachment_ids=(attachment.block_id,),
      )
    )
    tracked_block_ids.add(memo.block_id)
    reference = seed_block(BlockForm(resolver="core.text.v1", content="Reference"))
    assert reference.id is not None
    tracked_block_ids.add(reference.id)
    seed_relation(reference.id, attachment.block_id, "reference")

    with pytest.raises(AttachmentOwnershipError, match="is referenced"):
      async_runner.run(AttachmentApplicationService.delete(attachment.block_id))
    assert [
      relation.to_
      for relation in read_relations(
        memo.block_id, include_in=False, content="attachment:0"
      )
    ] == [attachment.block_id]

    updated = async_runner.run(
      MemoApplicationService.update(memo.block_id, None, attachment_ids=())
    )
    assert updated.attachment_ids == ()
    assert async_runner.run(
      AttachmentApplicationService.download(attachment.block_id, "referenced.png")
    ) == ("image/png", b"referenced")
    with TestSession() as session:
      assert session.get(StorageBlobModel, blob_id) is not None
      assert [
        relation.to_ for relation in read_relations(reference.id, db_session=session)
      ] == [attachment.block_id]
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_comment_http_round_trip_reads_committed_resolver_graph(
  memo_client,
):
  Extension._init_resolvers()
  client = memo_client
  assert client.portal is not None
  client.portal.call(StorageManager.setup_builtin_storages_async)
  headers = {"Authorization": "Bearer " + "memos_pat_" + "A" * 32}
  tracked_block_ids: set[int] = set()

  try:
    parent_response = client.post(
      "/memos/api/v1/memos",
      headers=headers,
      json={
        "content": "HTTP parent",
        "visibility": "PROTECTED",
        "createTime": "2026-08-01T08:00:00Z",
      },
    )
    assert parent_response.status_code == 200
    parent_id = int(parent_response.json()["name"].removeprefix("memos/"))
    tracked_block_ids.add(parent_id)

    comment_response = client.post(
      f"/memos/api/v1/memos/{parent_id}/comments",
      headers=headers,
      json={
        "content": "HTTP comment",
        "visibility": "PUBLIC",
        "createTime": "2026-08-01T08:01:00Z",
      },
    )
    assert comment_response.status_code == 200
    assert comment_response.json()["visibility"] == "PROTECTED"
    assert comment_response.json()["parent"] == f"memos/{parent_id}"
    comment_id = int(comment_response.json()["name"].removeprefix("memos/"))
    tracked_block_ids.add(comment_id)

    listed = client.get(
      f"/memos/api/v1/memos/{parent_id}/comments",
      headers=headers,
    )
    assert listed.status_code == 200
    assert [item["name"] for item in listed.json()["memos"]] == [f"memos/{comment_id}"]

    patched = client.patch(
      f"/memos/api/v1/memos/{comment_id}",
      headers=headers,
      json={"content": "HTTP comment updated", "visibility": "PUBLIC"},
    )
    assert patched.status_code == 200
    assert patched.json()["content"] == "HTTP comment updated"
    assert patched.json()["visibility"] == "PROTECTED"
    assert patched.json()["parent"] == f"memos/{parent_id}"

    removed = client.delete(
      f"/memos/api/v1/memos/{comment_id}",
      headers=headers,
    )
    assert removed.status_code == 200
    assert (
      client.get(
        f"/memos/api/v1/memos/{parent_id}/comments",
        headers=headers,
      ).json()["memos"]
      == []
    )
    with TestSession() as db_session:
      assert read_block(comment_id, db_session) is None
      assert read_block(parent_id, db_session) is not None
  finally:
    _cleanup(tracked_block_ids, set())


def test_primary_delete_succeeds_when_best_effort_attachment_cleanup_fails(async_runner):
  Extension._init_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()

  try:
    attachment_id, target_id = _seed_legacy_attachment(
      "residue.png", b"residue", tracked_block_ids, tracked_blob_ids
    )
    memo = async_runner.run(
      MemoApplicationService.create(
        CanonicalMemo(
          body="primary delete proof",
          created_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
          updated_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
        ),
        attachment_ids=(attachment_id,),
      )
    )
    tracked_block_ids.add(memo.block_id)

    # Ambiguous content must prevent cleanup without rolling back the primary deletion.
    seed_relation(attachment_id, target_id, "content")
    async_runner.run(MemoApplicationService.delete(memo.block_id))

    with TestSession() as db_session:
      assert read_block(memo.block_id, db_session) is None
      assert read_block(attachment_id, db_session) is not None
      assert read_block(target_id, db_session) is not None
      assert all(db_session.get(StorageBlobModel, key) for key in tracked_blob_ids)
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_missing_raw_bytes_are_404_without_fabricating_attachment_success(
  memo_client,
):
  Extension._init_resolvers()
  client = memo_client
  assert client.portal is not None
  client.portal.call(StorageManager.setup_builtin_storages_async)
  headers = {"Authorization": "Bearer " + "memos_pat_" + "A" * 32}
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()

  try:
    created = client.post(
      "/memos/api/v1/attachments",
      headers=headers,
      json={
        "filename": "missing.png",
        "type": "image/png",
        "content": "cmF3",
      },
    )
    assert created.status_code == 200
    attachment_id = int(created.json()["name"].removeprefix("attachments/"))
    tracked_block_ids.add(attachment_id)

    with TestSession() as db_session:
      content_block = read_block(attachment_id, db_session)
      assert content_block is not None
      pointer = PostgreSQLBlobPointer.model_validate_json(content_block.storage_pointer)
      tracked_blob_ids.add(pointer.blob_id)
      blob = db_session.get(StorageBlobModel, pointer.blob_id)
      assert blob is not None
      db_session.delete(blob)
      db_session.commit()

    missing = client.get(
      f"/memos/file/attachments/{attachment_id}/missing.png",
      headers=headers,
    )
    assert missing.status_code == 404
    with TestSession() as db_session:
      assert read_block(attachment_id, db_session) is not None
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_unknown_component_resolver_returns_500_instead_of_partial_memo_success(
  memo_client,
):
  Extension._init_resolvers()
  client = memo_client
  assert client.portal is not None
  client.portal.call(StorageManager.setup_builtin_storages_async)
  headers = {"Authorization": "Bearer " + "memos_pat_" + "A" * 32}
  tracked_block_ids: set[int] = set()

  try:
    assert client.portal is not None
    memo = client.portal.call(
      MemoApplicationService.create,
      CanonicalMemo(
        body="unknown resolver proof",
        created_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
        updated_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
      ),
    )
    tracked_block_ids.add(memo.block_id)
    with TestSession() as db_session:
      unknown = seed_block(
        BlockModel(
          resolver="extensions.memos.unknown.future",
          content="opaque",
        ),
        db_session,
      )
      assert unknown.id is not None
      tracked_block_ids.add(unknown.id)
      seed_relation(
        memo.block_id,
        unknown.id,
        "attachment:0",
        db_session,
      )
      db_session.commit()

    response = client.get(
      "/memos/api/v1/memos",
      headers=headers,
      params={"filter": 'creator == "users/inkcre"'},
    )
    assert response.status_code == 500
  finally:
    _cleanup(tracked_block_ids, set())


def test_concurrent_memos_cannot_claim_the_same_attachment(async_runner):
  import asyncio

  Extension._init_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  tracked_block_ids: set[int] = set()
  tracked_blob_ids = set()

  async def scenario():
    attachment = await AttachmentApplicationService.create(
      filename="ownership.txt", media_type="text/plain", content=b"exclusive"
    )
    _track_attachment(attachment, tracked_block_ids, tracked_blob_ids)
    results = await asyncio.gather(
      *(
        MemoApplicationService.create(
          CanonicalMemo(body=f"concurrent owner {index}", created_at=None, updated_at=None),
          attachment_ids=(attachment.block_id,),
        )
        for index in range(2)
      ),
      return_exceptions=True,
    )
    winners = [result for result in results if not isinstance(result, BaseException)]
    assert len(winners) == 1
    tracked_block_ids.add(winners[0].block_id)
    assert sum(isinstance(result, AttachmentOwnershipError) for result in results) == 1
    with TestSession() as db:
      owners = read_relations(
        attachment.block_id, include_out=False, content="attachment:0", db_session=db
      )
      assert len(owners) == 1 and owners[0].from_ == winners[0].block_id

  try:
    async_runner.run(scenario())
  finally:
    _cleanup(tracked_block_ids, tracked_blob_ids)


def test_moememos_offline_create_then_change_creation_time(memo_client):
  headers = {"Authorization": f"Bearer {PAT}"}
  route = "/memos/api/v1/memos"
  payload = {
    "content": "from iPad",
    "createTime": "2026-12-26T11:00:00Z",
    "updateTime": "2026-12-27T19:00:00+08:00",
    "attachments": [],
    "visibility": "PRIVATE",
  }
  created = memo_client.post(route, headers=headers, json=payload)
  assert created.status_code == 200, created.text
  name = created.json()["name"]
  path = f"/memos/api/v1/{name}"
  try:
    assert created.json()["updateTime"] == "2026-12-27T11:00:00Z"
    edited = memo_client.patch(
      path,
      headers=headers,
      params={
        "updateMask": (
          "update_time,content,visibility,pinned,attachments,create_time,location"
        )
      },
      json={
        **payload,
        "pinned": True,
        "createTime": "2026-12-25T11:00:00Z",
        "updateTime": "2026-12-28T11:00:00Z",
      },
    )
    assert edited.status_code == 200, edited.text
    listed = memo_client.get(
      route, headers=headers, params={"filter": 'creator == "users/inkcre"'}
    )
    (saved,) = (row for row in listed.json()["memos"] if row["name"] == name)
    assert saved["createTime"] == "2026-12-25T11:00:00Z"
    assert saved["updateTime"] == "2026-12-28T11:00:00Z"
    assert saved["pinned"] is True
  finally:
    memo_client.delete(path, headers=headers)
