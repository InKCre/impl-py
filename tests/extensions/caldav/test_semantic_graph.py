"""Cross-peer reuse, graph-only authority and legacy transition at the DAV boundary."""

import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from uuid import uuid4
import xml.etree.ElementTree as ET

import anyio
from aiohttp import web
import pytest
import sqlalchemy
import sqlmodel
import vobject  # pyrefly: ignore[untyped-import]
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app.core import CORE
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.info_base.storage.postgresql import (
  PostgreSQLBinaryStorage,
  PostgreSQLBlobPointer,
)
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from inkcre_core.schemas.info_base.storage import StorageBlobModel, StorageModel
from extensions.caldav import graph as dav_graph
from extensions.caldav.graph import DAVGraph, migrate_legacy_graph
from extensions.caldav.resolver import solve_resource
from extensions.caldav.schema import (
  CALENDAR,
  COLLECTION,
  CONTACT,
  LEGACY_CALENDAR,
  LEGACY_CONTACT,
  CollectionContent,
  LEGACY_COLLECTION,
  MEMBER,
  GraphContent,
  PropertyLink,
  ResourceContent,
)
from scripts.migrate_caldav_descriptions import migrate as migrate_descriptions
from tests.database import TestSession
from tests.extensions.caldav.test_dav_graph import (
  calendar,
  collection_token,
  create_calendar,
  dav as dav,
  nextcloud as nextcloud,
  sync_report,
)

pytestmark = pytest.mark.database

PHOTO = base64.b64decode(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNQXpAHAAIbATIqos84AAAAAElFTkSuQmCC"
)


def card(uid, phones=(("CELL", "+8613800000000"), ("WORK", "+8613900000000")), photo=PHOTO):
  lines = [
    "BEGIN:VCARD",
    "VERSION:3.0",
    f"UID:{uid}",
    "FN:Shared contact",
    "N:Contact;Shared;;;",
    "NOTE:Shared note",
    "X-UNKNOWN;X-PARAM=kept:retained",
  ]
  lines.extend(f"TEL;TYPE={label}:{phone}" for label, phone in phones)
  lines.append("PHOTO;ENCODING=b;TYPE=PNG:" + base64.b64encode(photo).decode())
  return "\r\n".join([*lines, "END:VCARD", ""])


async def resource_graph(path):
  async with graph_uow(repeatable_read=True) as uow:
    graph = DAVGraph(uow)
    await graph.load()
    collection_path, href = path.removeprefix("/caldav/").rsplit("/", 1)
    resource = graph.collections[collection_path].items[href]
    assert resource.block_id is not None
    root = await uow.blocks.get(resource.block_id)
    properties = graph.properties.get(resource.block_id, [])
    blocks = await uow.blocks.get_many(tuple(p.relation.to_block_id for p in properties))
    return root, properties, {b.id: b for b in blocks}


def test_embedded_photo_uses_pool_member_and_roundtrips_after_member_removal(dav):
  objects: dict[str, bytes] = {}

  async def webdav(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if request.method == "PUT":
      objects[name] = await request.read()
      return web.Response(status=201)
    return web.Response(body=objects[name])

  async def start():
    app = web.Application()
    app.router.add_route("*", "/photos/{name}", webdav)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, runner.addresses[0][1]

  runner, port = dav.portal.call(start)
  with TestSession() as session:
    remote = StorageModel(
      type="webdav",
      config={
        "endpoint": f"http://127.0.0.1:{port}/photos",
        "username": "test",
        "password": "test",
      },
    )
    session.add(remote)
    session.flush()
    remote_id = remote.id
    assert remote_id is not None
    pool = StorageModel(type="writable_pool", config={"storage_ids": [remote_id]})
    session.add(pool)
    session.flush()
    pool_id = pool.id
    assert pool_id is not None
    installed = session.get_one(ExtensionModel, "inkcre/caldav")
    installed.config = {**installed.config, "attachment_storage_id": pool_id}
    session.commit()

  tracked: set[int] = set()
  blob_id = None
  uid = uuid4().hex
  collection = "/caldav/inkcre/contacts/"
  path = f"{collection}{uid}.vcf"
  try:
    previous_token = collection_token(dav, collection)
    upload = dav.put(path, content=card(uid), headers={"If-None-Match": "*"})
    assert upload.status_code == 201, upload.text
    root, fields, blocks = dav.portal.call(resource_graph, path)
    tracked.update((root.id, *blocks.keys()))
    photo = next(
      blocks[p.relation.to_block_id] for p in fields if p.field.link.name == "PHOTO"
    )
    assert photo.storage == remote_id
    assert objects == {photo.content: PHOTO}
    stored = dav.get(path)
    assert vobject.readOne(stored.text).photo.value == PHOTO
    first_token = collection_token(dav, collection)
    assert first_token != previous_token

    def listed_etag():
      response = dav.request(
        "PROPFIND",
        collection,
        headers={"Depth": "1"},
        content='<propfind xmlns="DAV:"><prop><getetag/></prop></propfind>',
      )
      assert response.status_code == 207, response.text
      return next(
        node.findtext(".//{DAV:}getetag")
        for node in ET.fromstring(response.content).findall("{DAV:}response")
        if node.findtext("{DAV:}href") == path
      )

    assert listed_etag() == stored.headers["etag"]
    objects[photo.content] = PHOTO + b"updated at the external storage"
    changed_externally = listed_etag()
    assert changed_externally != stored.headers["etag"]
    assert changed_externally == dav.get(path).headers["etag"]
    objects[photo.content] = PHOTO

    with TestSession() as session:
      pool = session.get_one(StorageModel, pool_id)
      pool.config = {"storage_ids": [-4]}
      session.commit()
    assert vobject.readOne(dav.get(path).text).photo.value == PHOTO
    assert collection_token(dav, collection) == first_token
    updated_bytes = PHOTO + b"new attachment"
    changed = dav.put(
      path,
      content=card(uid, photo=updated_bytes),
      headers={"If-Match": stored.headers["etag"]},
    )
    assert changed.status_code == 204, changed.text
    _, fields, blocks = dav.portal.call(resource_graph, path)
    tracked.update(blocks.keys())
    new_photo = next(
      blocks[p.relation.to_block_id] for p in fields if p.field.link.name == "PHOTO"
    )
    assert new_photo.storage == -4
    blob_id = PostgreSQLBlobPointer.model_validate_json(new_photo.content).blob_id
    assert vobject.readOne(dav.get(path).text).photo.value == updated_bytes
    assert collection_token(dav, collection) != first_token
    assert objects == {photo.content: PHOTO}
  finally:

    async def cleanup():
      async with graph_uow() as uow:
        for block_id in tracked:
          await uow.blocks.delete(block_id)
        if blob_id is not None:
          await uow.storage.delete_blob(blob_id)
      await runner.cleanup()

    dav.portal.call(cleanup)
    with TestSession() as session:
      for storage_id in (pool_id, remote_id):
        session.delete(session.get_one(StorageModel, storage_id))
      session.commit()


def test_reusable_properties_reorder_shared_edits_and_publication_delete(dav):
  uid = uuid4().hex
  path = f"/caldav/inkcre/contacts/{uid}.vcf"
  assert dav.put(path, content=card(uid), headers={"If-None-Match": "*"}).status_code == 201
  root, fields, blocks = dav.portal.call(resource_graph, path)
  assert root.resolver == CONTACT
  remainder = GraphContent.model_validate_json(root.content).remainder
  assert "TEL" not in remainder and "PHOTO" not in remainder and "NOTE" not in remainder
  phones = {
    p.field.value: p.relation.to_block_id for p in fields if p.field.link.name == "TEL"
  }
  photo = next(
    blocks[p.relation.to_block_id] for p in fields if p.field.link.name == "PHOTO"
  )
  assert photo.resolver == "core.image.v1" and photo.storage == -4
  solved_photo = dav.portal.call(ResolverManager.get(photo).get_solved_content)
  assert solved_photo.width == 1 and solved_photo.height == 1
  assert all(blocks[block_id].resolver == "core.text.v1" for block_id in phones.values())

  async def cite():
    async with graph_uow() as uow:
      assert photo.id is not None
      await uow.blocks.edit_block(
        photo.id,
        content=FileMetadata(filename="contact.png", media_type="image/png").wrap(
          photo.storage_pointer
        ),
      )
      note = await uow.blocks.create(
        BlockForm(resolver="core.text.v1", content="This contact photo is evidence.")
      )
      assert note.id is not None
      relation = await uow.relations.create(note.id, photo.id, "evidence")
      root_reference = await uow.relations.create(note.id, root.id, "contact")
      return relation.id, root_reference.id

  citation, root_citation = dav.portal.call(cite)
  before = dav.get(path)
  assert before.status_code == 200
  assert vobject.readOne(before.text).photo.value == PHOTO
  reordered = card(uid, phones=(("HOME", "+8613900000000"), ("CELL", "+8613800000000")))
  assert (
    dav.put(
      path, content=reordered, headers={"If-Match": before.headers["etag"]}
    ).status_code
    == 204
  )
  _, fields, _ = dav.portal.call(resource_graph, path)
  assert phones == {
    p.field.value: p.relation.to_block_id for p in fields if p.field.link.name == "TEL"
  }

  async def peer_update():
    async with graph_uow() as uow:
      await uow.blocks.edit_block(phones["+8613800000000"], content="+8613800000001")

  async def peer_update_blob():
    async with graph_uow() as uow:
      storage = StorageManager.from_record(await uow.storage.get(-4))
      assert isinstance(storage, PostgreSQLBinaryStorage)
      await storage.update_content(photo.storage_pointer, PHOTO + b"updated", uow.storage)

  before = dav.get(path)
  collection = "/caldav/inkcre/contacts/"
  token = collection_token(dav, collection)
  original_export = dav.get(collection)
  assert original_export.status_code == 200 and "+8613800000000" in original_export.text
  dav.portal.call(peer_update)
  after_text = collection_token(dav, collection)
  assert after_text != token
  updated_export = dav.get(collection)
  assert updated_export.status_code == 200 and "+8613800000001" in updated_export.text
  dav.portal.call(peer_update_blob)
  assert collection_token(dav, collection) != after_text
  updated_photo = dav.get(collection)
  assert updated_photo.status_code == 200
  assert any(
    record.uid.value == uid and record.photo.value == PHOTO + b"updated"
    for record in vobject.readComponents(updated_photo.text)
  )
  updated = dav.get(path)
  assert (
    "+8613800000001" in updated.text and updated.headers["etag"] != before.headers["etag"]
  )
  assert vobject.readOne(updated.text).photo.value == PHOTO + b"updated"
  assert (
    dav.put(
      path, content=reordered, headers={"If-Match": before.headers["etag"]}
    ).status_code
    == 412
  )

  changed = card(uid, photo=PHOTO + b"new-source-photo")
  assert (
    dav.put(
      path, content=changed, headers={"If-Match": updated.headers["etag"]}
    ).status_code
    == 204
  )
  _, next_fields, _ = dav.portal.call(resource_graph, path)
  next_photo = next(
    p.relation.to_block_id for p in next_fields if p.field.link.name == "PHOTO"
  )
  assert next_photo != photo.id
  assert dav.delete(path, headers={"If-Match": dav.get(path).headers["etag"]}).is_success
  assert dav.get(path).status_code == 404

  async def retained():
    async with graph_uow() as uow:
      assert await uow.relations.get_by_id(citation) is not None
      assert await uow.relations.get_by_id(root_citation) is not None
      original_photo = await uow.blocks.get(photo.id)
      assert original_photo is not None
      storage = StorageManager.from_record(await uow.storage.get(-4))
      assert isinstance(storage, PostgreSQLBinaryStorage)
      assert (
        await storage.read_content(original_photo.storage_pointer, uow.storage)
        == PHOTO + b"updated"
      )
      assert await uow.blocks.get(root.id) is not None
    assert (
      vobject.readOne((await solve_resource(root.id)).text).photo.value
      == PHOTO + b"new-source-photo"
    )

  dav.portal.call(retained)


def task(uid, parent=None):
  return "\r\n".join(
    [
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//InKCre//test//EN",
      "BEGIN:VTODO",
      "DTSTAMP:20261021T000000Z",
      *([f"RELATED-TO;RELTYPE=PARENT:{parent}"] if parent else []),
      "SUMMARY:Graph task",
      f"UID:{uid}",
      "END:VTODO",
      "END:VCALENDAR",
      "",
    ]
  )


def test_task_put_versions_allow_immediate_edit_and_protect_peer_completion(dav, nextcloud):
  path = create_calendar(dav)
  href = path + "mobile.ics"
  other = path + "other.ics"
  mobile = {"User-Agent": "DAVx5/test"}
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  body = task(uuid4().hex).replace(
    "END:VTODO",
    "SEQUENCE:0\r\nDESCRIPTION:手机\r\n 备注\r\nDUE;VALUE=DATE:20261224\r\n"
    "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nDESCRIPTION:提醒\r\n"
    "END:VALARM\r\nEND:VTODO",
  )
  try:
    created = dav.put(href, content=body, headers={**mobile, "If-None-Match": "*"})
    assert created.status_code == 201
    assert created.headers.get("etag") == f'"{sha256(body.encode()).hexdigest()}"'
    # No intervening GET or REPORT. DAVx⁵ has only the PUT response to work with.
    edited = body.replace("SEQUENCE:0", "SEQUENCE:1").replace("20261224", "20261225")
    saved = dav.put(
      href, content=edited, headers={**mobile, "If-Match": created.headers["etag"]}
    )
    assert saved.status_code == 204
    digest = sha256(edited.encode()).hexdigest()
    assert saved.headers.get("etag") == f'"{digest}"'
    assert nextcloud.jobs()[0].parameters["content_sha256"] == digest
    stored = dav.get(href)
    assert (
      stored.content == edited.encode() and stored.headers["etag"] == saved.headers["etag"]
    )

    completed = edited.replace("SEQUENCE:1", "SEQUENCE:2\r\nSTATUS:COMPLETED")
    peer = dav.put(href, content=completed, headers={"If-Match": saved.headers["etag"]})
    assert peer.status_code == 204
    assert dav.put(other, content=task(uuid4().hex)).status_code == 201
    stale = dav.put(
      href, content=body, headers={**mobile, "If-Match": saved.headers["etag"]}
    )
    assert stale.status_code == 412
    assert dav.put(href, content=body, headers=mobile).status_code == 428
    assert dav.get(href).content == completed.encode()
    # DAVx⁵ lists member versions before fetching the changed bodies.
    listing = dav.request(
      "PROPFIND",
      path,
      headers={**mobile, "Depth": "1"},
      content='<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/></D:prop></D:propfind>',
    )
    assert listing.status_code == 207
    versions = {
      r.findtext("{DAV:}href"): r.findtext(".//{DAV:}getetag")
      for r in ET.fromstring(listing.content).findall("{DAV:}response")
    }
    assert versions[href] == peer.headers["etag"]
    assert versions[other] == dav.get(other).headers["etag"]
    report = dav.request(
      "REPORT",
      path,
      headers={**mobile, "Depth": "1"},
      content=(
        '<C:calendar-multiget xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:D="DAV:">'
        "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
        f"<D:href>{href}</D:href><D:href>{other}</D:href></C:calendar-multiget>"
      ),
    )
    assert report.status_code == 207
    responses = {
      r.findtext("{DAV:}href"): r
      for r in ET.fromstring(report.content).findall("{DAV:}response")
    }
    assert set(responses) == {href, other}
    for name, entry in responses.items():
      assert entry.findtext(".//{DAV:}getetag") == versions[name]
    assert responses[href].findtext(
      ".//{urn:ietf:params:xml:ns:caldav}calendar-data"
    ) == completed.replace("\r\n", "\n")
  finally:
    dav.delete(path)


@pytest.mark.parametrize("variant", ["lf", "linked", "sanitized"])
def test_transformed_task_put_omits_validator(dav, variant):
  path = create_calendar(dav)
  href = path + "changed.ics"
  body = task(uuid4().hex)
  if variant == "lf":
    body = body.replace("\r\n", "\n")
  elif variant == "linked":
    body = body.replace("SUMMARY:", "URL:https://example.org/\r\nSUMMARY:")
  else:
    body = body.replace("SUMMARY:", "SUMMARY:\x01")
  try:
    created = dav.put(href, content=body)
    assert created.status_code == 201
    assert "etag" not in created.headers and "last-modified" not in created.headers
    assert dav.get(href).content != body.encode()
  finally:
    dav.delete(path)


def test_repeat_save_redelivers_task_version_before_rescheduling(dav, nextcloud):
  path = create_calendar(dav)
  href = path + "due.ics"
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  try:
    today = task(uuid4().hex).replace(
      "END:VTODO",
      "DTSTART;VALUE=DATE:20261222\r\nDUE;VALUE=DATE:20261222\r\nEND:VTODO",
    )
    assert dav.put(path + "other.ics", content=task(uuid4().hex)).status_code == 201
    assert dav.put(href, content=today).status_code == 201
    before = dav.get(href)
    tag = before.headers["etag"]
    token = collection_token(dav, path)
    created = nextcloud.jobs()[0]
    # An exact replay already gives the writer a validator.
    exact = dav.put(href, content=before.content, headers={"If-Match": tag})
    assert exact.status_code == 204 and exact.headers["etag"] == tag
    assert collection_token(dav, path) == token

    for body in (
      before.text.replace("20261021T000000Z", "20261021T010000Z"),
      before.text.replace("\r\n", "\n"),
    ):
      saved = dav.put(href, content=body, headers={"If-Match": tag})
      assert saved.status_code == 204 and "etag" not in saved.headers
      changes = sync_report(dav, path, token)
      assert changes.status_code == 207
      document = ET.fromstring(changes.content)
      assert [e.text for e in document.findall(".//{DAV:}href")] == [href]
      refreshed = document.findtext(".//{DAV:}getetag")
      assert refreshed == tag
      tag = refreshed
      token = document.findtext("{DAV:}sync-token")
      assert token and token == collection_token(dav, path)
      empty = sync_report(dav, path, token)
      assert empty.status_code == 207
      assert not ET.fromstring(empty.content).findall("{DAV:}response")

    current = dav.get(href)
    assert current.content == before.content and current.headers["etag"] == tag
    assert nextcloud.jobs()[0].id == created.id
    tomorrow = current.text.replace("20261222", "20261223")
    rejected = dav.put(href, content=tomorrow, headers={"If-None-Match": "*"})
    assert rejected.status_code == 412
    assert collection_token(dav, path) == token
    assert dav.put(href, content=tomorrow, headers={"If-Match": tag}).status_code == 204
    assert dav.put(href, content=today, headers={"If-Match": tag}).status_code == 412
    assert "DUE;VALUE=DATE:20261223" in dav.get(href).text
    updated = nextcloud.jobs()[0]
    assert updated.parameters["resource_id"] == created.parameters["resource_id"]
    assert updated.parameters["predecessor_id"] == created.id
  finally:
    dav.delete(path)


def test_resync_downgrade_restores_old_envelope_without_rewriting_task(dav, nextcloud):
  path = create_calendar(dav)
  href = path + "rollback.ics"
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  assert dav.portal is not None
  try:
    assert dav.put(href, content=task(uuid4().hex)).status_code == 201
    before = dav.get(href)
    original, _, _ = dav.portal.call(resource_graph, href)
    tag = before.headers["etag"]
    job_id = nextcloud.jobs()[0].id
    saved = dav.put(
      href, content=before.text.replace("\r\n", "\n"), headers={"If-Match": tag}
    )
    assert saved.status_code == 204 and "etag" not in saved.headers
    marked, _, _ = dav.portal.call(resource_graph, href)
    assert GraphContent.model_validate_json(marked.content).resync == 1
    assert dav.portal.call(dav_graph.remove_resync_markers) >= 1
    assert dav.portal.call(dav_graph.remove_resync_markers) == 0
    restored, _, _ = dav.portal.call(resource_graph, href)
    assert restored.content == original.content
    current = dav.get(href)
    assert current.content == before.content and current.headers["etag"] == tag
    assert nextcloud.jobs()[0].id == job_id
  finally:
    dav.delete(path)


def test_resaved_task_note_edit_requires_a_version_and_preserves_literal_marks(
  dav, monkeypatch
):
  from extensions.caldav import sync_observation

  path = create_calendar(dav)
  href = path + "resave.ics"
  apple = {"User-Agent": "dataaccessd/1.0"}
  events = []
  original = task(uuid4().hex).replace(
    "END:VTODO", "DESCRIPTION:private-first\\nprivate-second\r\nEND:VTODO"
  )
  try:
    assert dav.put(href, content=original).status_code == 201
    stored = dav.get(href)
    tag = stored.headers["etag"]
    token = collection_token(dav, path)
    resave = stored.text.replace("20261021T000000Z", "20261021T010000Z")
    saved = dav.put(href, content=resave, headers={**apple, "If-Match": tag})
    assert saved.status_code == 204 and "etag" not in saved.headers
    refreshed = collection_token(dav, path)
    assert refreshed != token

    note = resave.replace(
      "private-first\\nprivate-second", "- [ ] private-first\\n[ ] private-second"
    )
    assert note != resave
    # No telemetry or body sampling should be required for correct HTTP handling.
    monkeypatch.setattr(sync_observation, "current_observability", lambda: None)
    missing = dav.put(href, content=note, headers=apple)
    assert missing.status_code == 428
    assert "If-Match" in missing.text and missing.headers["cache-control"] == "no-store"
    monkeypatch.setattr(sync_observation, "current_observability", lambda: object())
    monkeypatch.setattr(
      sync_observation, "emit_event", lambda _, attrs: events.append(attrs)
    )
    for condition, status, kind in (
      ({}, 428, "missing"),
      ({"If-None-Match": "*"}, 412, "create"),
      ({"If-Match": "*"}, 412, "wildcard"),
      ({"If-Match": '"private-tag"'}, 412, "other"),
      ({"If-Match": '"' + "0" * 64 + '"'}, 412, "version"),
    ):
      assert (
        dav.put(href, content=note, headers={**apple, **condition}).status_code == status
      )
      event = events[-1]
      assert event["inkcre.caldav.conflict.condition"] == kind
      assert (
        event["inkcre.caldav.conflict.request_version"] == sha256(note.encode()).hexdigest()
      )
      assert event["inkcre.caldav.conflict.description_change"] == "edited"
      assert "inkcre.caldav.conflict.snapshot" not in event
      assert event["inkcre.caldav.conflict.current_version"] == tag.strip('"')
      assert "description" in event["inkcre.caldav.conflict.differing_fields"]
    assert "private" not in repr(events)
    current = dav.get(href)
    assert current.content == stored.content and current.headers["etag"] == tag
    assert collection_token(dav, path) == refreshed
    edited = dav.put(
      href, content=note, headers={**apple, "If-Match": current.headers["etag"]}
    )
    assert edited.status_code == 204
    assert edited.headers["etag"] != tag
    assert (
      dav.put(href, content=stored.content, headers={"If-Match": tag}).status_code == 412
    )
    final = dav.get(href)
    assert final.headers["etag"] == edited.headers["etag"]
    changes = sync_report(dav, path, token)
    assert changes.status_code == 207
    changed = ET.fromstring(changes.content).find("{DAV:}response")
    assert changed is not None and changed.findtext("{DAV:}href") == href
    assert changed.findtext(".//{DAV:}getetag") == final.headers["etag"]
    assert (
      vobject.readOne(final.text).vtodo.description.value
      == "- [ ] private-first\n[ ] private-second"
    )
  finally:
    dav.delete(path)


def test_task_completion_survives_timestamp_only_resave(dav):
  path = create_calendar(dav)
  href = path + "complete.ics"
  mobile = {"User-Agent": "DAVx5/test"}
  apple = {"User-Agent": "dataaccessd/1.0"}
  original = task(uuid4().hex).replace(
    "END:VTODO",
    "LAST-MODIFIED:20261021T000000Z\r\nDESCRIPTION:Keep this note\r\nEND:VTODO",
  )
  try:
    created = dav.put(href, content=original, headers={**mobile, "If-None-Match": "*"})
    assert created.status_code == 201
    before = dav.get(href)
    etag = before.headers["etag"]
    assert created.headers.get("etag") == etag
    token = collection_token(dav, path)

    resaved = before.text.replace("20261021T000000Z", "20261021T010000Z")
    assert resaved != before.text
    resave = dav.put(href, content=resaved, headers={**apple, "If-Match": etag})
    assert resave.status_code == 204
    after = dav.get(href)
    assert after.headers["etag"] == etag and after.content == before.content
    assert "etag" not in resave.headers
    changes = sync_report(dav, path, token)
    assert changes.status_code == 207
    assert ET.fromstring(changes.content).findtext(".//{DAV:}getetag") == etag

    completed = before.text.replace(
      "END:VTODO",
      "STATUS:COMPLETED\r\nPERCENT-COMPLETE:100\r\nCOMPLETED:20261021T020000Z\r\nEND:VTODO",
    )
    response = dav.put(href, content=completed, headers={**mobile, "If-Match": etag})
    assert response.status_code == 204
    final = dav.get(href)
    assert "COMPLETED:20261021T020000Z" in final.text
    assert "DESCRIPTION:Keep this note" in final.text
    assert final.headers["etag"] != etag

    stale = dav.put(href, content=resaved, headers={**apple, "If-Match": etag})
    assert stale.status_code == 412
    assert dav.get(href).content == final.content
  finally:
    dav.delete(path)


@pytest.mark.parametrize(
  ("old_line", "new_line", "category"),
  [
    ("SUMMARY:Graph task", "SUMMARY:private-renamed-task", "title"),
    ("DUE:20261021T010000Z", "DUE:20261022T010000Z", "schedule"),
    (
      "ACKNOWLEDGED:20261021T000000Z",
      "ACKNOWLEDGED:20261021T010000Z",
      "alarm-acknowledgment",
    ),
    ("X-APPLE-SORT-ORDER:10", "X-APPLE-SORT-ORDER:11", "sort-order"),
    ("CREATED:20261021T000000Z", "CREATED:20261020T000000Z", "creation-time"),
    ("CALSCALE:GREGORIAN", "CALSCALE:JULIAN", "calendar-scale"),
    ("SEQUENCE:1", "SEQUENCE:2", "sequence"),
    ("X-PRIVATE-PROPERTY:old", "X-PRIVATE-PROPERTY:new", "other"),
  ],
)
def test_independent_task_edit_rejects_stale_completion(
  dav, monkeypatch, old_line, new_line, category
):
  from extensions.caldav import sync_observation

  events = []
  monkeypatch.setattr(sync_observation, "current_observability", lambda: object())
  monkeypatch.setattr(sync_observation, "emit_event", lambda _, attrs: events.append(attrs))
  path = create_calendar(dav)
  href = path + "complete.ics"
  original = (
    task(uuid4().hex)
    .replace("BEGIN:VTODO", "CALSCALE:GREGORIAN\r\nBEGIN:VTODO")
    .replace(
      "END:VTODO",
      "CREATED:20261021T000000Z\r\nDUE:20261021T010000Z\r\nSEQUENCE:1\r\n"
      "X-APPLE-SORT-ORDER:10\r\nX-PRIVATE-PROPERTY:old\r\n"
      "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER;RELATED=END:PT0S\r\n"
      "DESCRIPTION:private-alarm\r\nACKNOWLEDGED:20261021T000000Z\r\n"
      "END:VALARM\r\nEND:VTODO",
    )
  )
  try:
    created = dav.put(href, content=original, headers={"If-None-Match": "*"})
    assert created.status_code == 201
    before = dav.get(href)
    etag = before.headers["etag"]
    amended = before.text.replace(old_line, new_line)
    assert amended != before.text
    update = dav.put(
      href, content=amended, headers={"If-Match": etag, "User-Agent": "dataaccessd/1.0"}
    )
    assert update.status_code == 204 and update.headers["etag"] != etag

    completed = before.text.replace(
      "END:VTODO", "STATUS:COMPLETED\r\nCOMPLETED:20261021T020000Z\r\nEND:VTODO"
    )
    stale = dav.put(
      href, content=completed, headers={"If-Match": etag, "User-Agent": "DAVx5/test"}
    )
    assert stale.status_code == 412
    stored = dav.get(href)
    assert new_line in stored.text and "STATUS:COMPLETED" not in stored.text
    assert stored.headers["etag"] == update.headers["etag"]
    _, _, written, rejected, _ = events
    assert written["inkcre.caldav.put.changed_fields"] == [category]
    assert rejected["inkcre.caldav.conflict.current_version"] == stored.headers[
      "etag"
    ].strip('"')
    assert rejected["inkcre.caldav.conflict.current_completed"] is False
    if category == "schedule":
      assert rejected["inkcre.caldav.conflict.schedule_fields"] == ["due"]
    else:
      assert "inkcre.caldav.conflict.schedule_fields" not in rejected
    assert rejected["inkcre.caldav.conflict.request_completed"] is True
    assert (
      rejected["inkcre.caldav.conflict.request_completed_at"] == "2026-10-21T02:00:00+00:00"
    )
    assert rejected["inkcre.caldav.conflict.differing_fields"] == sorted(
      [category, "completion"]
    )
    assert "X-PRIVATE-PROPERTY" not in repr(events)
    assert "private" not in repr(events).lower()
  finally:
    dav.delete(path)


def test_calendar_index_retains_business_hits_and_only_indexes_linked_url_once(dav):
  path = create_calendar(dav)
  href = path + "scheduled.ics"
  uid = uuid4().hex
  body, linked, metadata = (prefix + uid[:10] for prefix in ("body", "link", "meta"))
  text = task(uid).replace(
    "END:VTODO",
    f"DESCRIPTION:{body}\\nowner\\, name\r\n"
    f"URL:https://example.invalid/{linked}\r\n"
    f"X-CLIENT:{metadata}\r\n"
    "DTSTART;TZID=Asia/Hong_Kong:20270104T092300\r\n"
    "DUE;TZID=Asia/Hong_Kong:20270104T112300\r\n"
    "STATUS:IN-PROCESS\r\nRRULE:FREQ=WEEKLY;COUNT=37\r\nEND:VTODO",
  )
  assert dav.portal is not None

  def hits(query):
    result = dav.portal.call(LexicalRetrievalManager.retrieve_local, query)
    return {match.block.id for match in result.matches}

  try:
    assert dav.put(href, content=text, headers={"If-None-Match": "*"}).status_code == 201
    root, (url,), _ = dav.portal.call(resource_graph, href)
    before = dav.get(href)
    token = collection_token(dav, path)
    assert linked in before.text and metadata in before.text

    dav.portal.call(
      LexicalRetrievalManager.maintain,
      LexicalMaintenanceOptions(after_block=min(root.id, url.relation.to_block_id) - 1),
    )
    for query in (
      uid,
      body,
      "owner, name",
      "20270104T112300",
      "Asia/Hong_Kong",
      "IN-PROCESS",
      "FREQ=WEEKLY;COUNT=37",
    ):
      assert root.id in hits(query)
    assert hits(linked) == {url.relation.to_block_id}
    assert root.id not in hits(metadata)

    after = dav.get(href)
    assert (
      after.content == before.content and after.headers["etag"] == before.headers["etag"]
    )
    assert collection_token(dav, path) == token
  finally:
    dav.delete(path)


def test_description_migration_preserves_referenced_values_and_search(dav):
  path = create_calendar(dav)
  href = path + "task.ics"
  uid = uuid4().hex
  body, reminder = f"graph migration body {uid[:12]}", "original reminder"
  body_line = f"DESCRIPTION;LANGUAGE=en:{body}\r\n"
  reminder_line = f"DESCRIPTION:{reminder}\r\n"
  text = task(uid).replace(
    "END:VTODO",
    body_line
    + "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\n"
    + reminder_line
    + "END:VALARM\r\nEND:VTODO",
  )
  assert dav.portal is not None

  async def seed_legacy(root_id):
    async with graph_uow() as uow:
      root = await uow.blocks.get(root_id)
      assert root is not None
      content = GraphContent.model_validate_json(root.content)
      content.remainder = content.remainder.replace(body_line, "").replace(
        reminder_line, ""
      )
      await uow.blocks.edit_block(
        root_id, content=content.model_dump_json(exclude_none=True)
      )
      body_block, reminder_block, citation = await uow.blocks.create_many(
        BlockForm(resolver="core.text.v1", content=value)
        for value in (body, reminder, "Cites the reminder")
      )
      assert body_block.id and reminder_block.id and citation.id
      for alarm, target_id, params in (
        (None, body_block.id, {"LANGUAGE": ["en"]}),
        (0, reminder_block.id, {}),
      ):
        link = PropertyLink(
          component=("VTODO", uid, ""),
          alarm=alarm,
          name="DESCRIPTION",
          params=params,
          position=0,
          representation="text",
        )
        await uow.relations.create(root_id, target_id, link.to_relation())
      await uow.relations.create(citation.id, reminder_block.id, "citation")
      return body_block.id, reminder_block.id

  async def migrate(apply):
    async with CORE.sessions.begin() as session:
      return await migrate_descriptions(session, apply=apply)

  async def search_body(root_id):
    await LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(after_block=root_id - 1, max_records=1),
      materialize_missing=False,
    )
    return await LexicalRetrievalManager.retrieve_local(body)

  async def edit_reminder(block_id):
    async with graph_uow() as uow:
      await uow.blocks.edit_block(block_id, content="updated reminder through reference")

  try:
    baseline = dav.portal.call(migrate, False)
    assert dav.put(href, content=text, headers={"If-None-Match": "*"}).status_code == 201
    root, fields, _ = dav.portal.call(resource_graph, href)
    assert not fields
    body_id, reminder_id = dav.portal.call(seed_legacy, root.id)
    before = dav.get(href)
    assert body in before.text and reminder in before.text
    old_token = collection_token(dav, path)
    preview = dav.portal.call(migrate, False)
    assert {key: value - baseline[key] for key, value in preview.items()} == {
      "resources": 1,
      "relations": 1,
      "retirable_value_blocks": 1,
      "retained_linked_blocks": 1,
    }
    assert collection_token(dav, path) == old_token
    assert dav.portal.call(migrate, True) == preview
    assert dav.portal.call(migrate, True)["relations"] == 0
    after = dav.get(href)
    assert (
      after.content == before.content and after.headers["etag"] == before.headers["etag"]
    )
    assert collection_token(dav, path) != old_token
    edited = after.text.replace("Graph task", "Renamed task")
    assert (
      dav.put(href, content=edited, headers={"If-Match": after.headers["etag"]}).status_code
      == 204
    )
    migrated_root, (link,), _ = dav.portal.call(resource_graph, href)
    assert migrated_root.id == root.id and link.relation.to_block_id == reminder_id
    with TestSession() as session:
      assert session.get(BlockModel, body_id) is None
    result = dav.portal.call(search_body, root.id)
    assert result.matches[0].block.id == root.id
    dav.portal.call(edit_reminder, reminder_id)
    assert "updated reminder through reference" in dav.get(href).text
  finally:
    dav.delete(path)


def test_child_before_parent_becomes_a_real_relation_and_survives_unpublish(dav):
  path = create_calendar(dav)
  child_uid, parent_uid = uuid4().hex, uuid4().hex
  child_path, parent_path = path + "child.ics", path + "parent.ics"
  try:
    assert (
      dav.put(
        child_path, content=task(child_uid, parent_uid), headers={"If-None-Match": "*"}
      ).status_code
      == 201
    )
    child, fields, blocks = dav.portal.call(resource_graph, child_path)
    reference = next(p for p in fields if p.field.link.name == "RELATED-TO")
    assert blocks[reference.relation.to_block_id].resolver == "core.text.v1"
    assert (
      dav.put(
        parent_path, content=task(parent_uid), headers={"If-None-Match": "*"}
      ).status_code
      == 201
    )
    parent, _, _ = dav.portal.call(resource_graph, parent_path)
    child, fields, _ = dav.portal.call(resource_graph, child_path)
    assert (
      next(p.relation.to_block_id for p in fields if p.field.link.name == "RELATED-TO")
      == parent.id
    )
    assert "RELATED-TO" not in GraphContent.model_validate_json(child.content).remainder
    assert dav.delete(parent_path).is_success
    assert parent_uid in dav.get(child_path).text
  finally:
    dav.delete(path)


def test_single_put_limits_semantic_reads_and_rebinds_existing_peer_members(
  dav, monkeypatch
):
  path = create_calendar(dav)
  child_uid, parent_uid, edit_uid = (uuid4().hex for _ in range(3))
  child_path, edit_path = path + "child.ics", path + "edit.ics"
  child_text = task(child_uid, parent_uid).replace(
    "END:VTODO", "DESCRIPTION:Keep\r\nEND:VTODO"
  )
  create = {"If-None-Match": "*"}

  async def add_parent():
    async with graph_uow() as uow:
      (collection,) = await uow.blocks.find_json_field_many(
        dav_graph.COLLECTION_RESOLVERS,
        "path",
        values={path.removeprefix("/caldav/").rstrip("/")},
      )
      parent = await uow.blocks.create(
        BlockForm(
          resolver=CALENDAR,
          content=GraphContent(
            href="parent.ics", remainder=task(parent_uid)
          ).model_dump_json(),
        )
      )
      assert collection.id is not None and parent.id is not None
      membership = await uow.relations.create(collection.id, parent.id, MEMBER)
      return parent.id, membership.id

  async def withdraw_parent(membership_id):
    async with graph_uow() as uow:
      await uow.relations.delete_many((membership_id,))

  full_reads, semantic_reads = set(), set()
  load_resources = DAVGraph._load_resources
  semantic_value = dav_graph.semantic_value

  async def record_roots(self, objects, *, lock):
    blocks = tuple(objects)
    full_reads.update(block.id for block in blocks)
    await load_resources(self, blocks, lock=lock)

  async def record_semantic_value(block, uow, *, lock=False):
    semantic_reads.add(block.id)
    return await semantic_value(block, uow, lock=lock)

  try:
    assert dav.put(child_path, content=child_text, headers=create).status_code == 201
    before = dav.put(edit_path, content=task(edit_uid), headers=create)
    assert before.status_code == 201
    edit, _, _ = dav.portal.call(resource_graph, edit_path)
    _, original, _ = dav.portal.call(resource_graph, child_path)
    parent_id, membership_id = dav.portal.call(add_parent)
    old_reference = next(p.relation for p in original if p.field.link.name == "RELATED-TO")

    with monkeypatch.context() as patch:
      patch.setattr(DAVGraph, "_load_resources", record_roots)
      patch.setattr(dav_graph, "semantic_value", record_semantic_value)
      duplicate = dav.put(path + "duplicate.ics", content=task(parent_uid), headers=create)
      assert duplicate.status_code == 409 and "no-uid-conflict" in duplicate.text
      after = dav.put(
        edit_path,
        content=task(edit_uid).replace("Graph task", "Edited task"),
        headers={"If-Match": before.headers["etag"]},
      )
      assert after.status_code == 204
      unique = dav.put(path + "unique.ics", content=task(uuid4().hex), headers=create)
      assert unique.status_code == 201

    assert full_reads == {edit.id}
    assert semantic_reads == {old_reference.to_block_id}
    child, fields, _ = dav.portal.call(resource_graph, child_path)
    assert "DESCRIPTION:Keep" in GraphContent.model_validate_json(child.content).remainder
    assert all(p.field.link.name != "DESCRIPTION" for p in fields)
    reference = next(p.relation for p in fields if p.field.link.name == "RELATED-TO")
    assert reference.id == old_reference.id and reference.to_block_id == parent_id

    dav.portal.call(withdraw_parent, membership_id)
    updated = dav.put(
      edit_path, content=task(edit_uid), headers={"If-Match": after.headers["etag"]}
    )
    assert updated.status_code == 204
    _, fields, _ = dav.portal.call(resource_graph, child_path)
    reference = next(p.relation for p in fields if p.field.link.name == "RELATED-TO")
    assert reference.id == old_reference.id and reference.to_block_id == parent_id
    assert parent_uid in dav.get(child_path).text
  finally:
    dav.delete(path)


@pytest.mark.parametrize("linked", [False, True], ids=["standalone", "subtask"])
def test_complete_existing_task_without_loading_sibling_members(dav, monkeypatch, linked):
  path = create_calendar(dav)
  parent_uid, child_uid, own_uid = (uuid4().hex for _ in range(3))
  own_path = path + "complete.ics"
  create = {"If-None-Match": "*"}
  try:
    assert (
      dav.put(path + "parent.ics", content=task(parent_uid), headers=create).status_code
      == 201
    )
    child_path = path + "child.ics"
    assert (
      dav.put(child_path, content=task(child_uid, parent_uid), headers=create).status_code
      == 201
    )
    original = task(own_uid, parent_uid if linked else None)
    old = dav.put(own_path, content=original, headers=create)
    assert old.status_code == 201
    parent, _, _ = dav.portal.call(resource_graph, path + "parent.ics")
    reference_paths = (child_path, own_path) if linked else (child_path,)

    def references():
      edges = []
      for reference_path in reference_paths:
        _, fields, _ = dav.portal.call(resource_graph, reference_path)
        (edge,) = (p.relation for p in fields if p.field.link.name == "RELATED-TO")
        assert edge.to_block_id == parent.id
        edges.append(edge.id)
      return edges

    original_references = references()
    membership_reads = []
    read_members = DAVGraph._put_member_roots

    async def record_collection_read(self, collection):
      membership_reads.append(collection.content.path)
      return await read_members(self, collection)

    with monkeypatch.context() as patch:
      patch.setattr(DAVGraph, "_put_member_roots", record_collection_read)
      completed = original.replace(
        "END:VTODO", "STATUS:COMPLETED\r\nCOMPLETED:20261202T101307Z\r\nEND:VTODO"
      )
      response = dav.put(
        own_path, content=completed, headers={"If-Match": old.headers["etag"]}
      )
      assert response.status_code == 204
      assert (
        dav.put(
          own_path, content=original, headers={"If-Match": old.headers["etag"]}
        ).status_code
        == 412
      )
      downloaded = dav.get(own_path)
      assert downloaded.status_code == 200
      assert downloaded.headers["etag"] != old.headers["etag"]
      assert "STATUS:COMPLETED" in downloaded.text
      assert references() == original_references

      undone = dav.put(
        own_path, content=original, headers={"If-Match": downloaded.headers["etag"]}
      )
      assert undone.status_code == 204

    assert membership_reads == []
    downloaded = dav.get(own_path)
    assert downloaded.status_code == 200
    assert downloaded.headers["etag"] == undone.headers["etag"]
    assert "STATUS:COMPLETED" not in downloaded.text
    assert references() == original_references
  finally:
    dav.delete(path)


def test_adding_another_reference_to_same_uid_resolves_both_edges(dav):
  path = create_calendar(dav)
  parent_uid, child_uid = uuid4().hex, uuid4().hex
  parent_path, child_path = path + "parent.ics", path + "child.ics"
  create = {"If-None-Match": "*"}
  try:
    assert dav.put(parent_path, content=task(parent_uid), headers=create).status_code == 201
    original = task(child_uid, parent_uid)
    before = dav.put(child_path, content=original, headers=create)
    assert before.status_code == 201
    parent, _, _ = dav.portal.call(resource_graph, parent_path)
    _, fields, _ = dav.portal.call(resource_graph, child_path)
    (old_edge,) = (p.relation for p in fields if p.field.link.name == "RELATED-TO")

    expanded = original.replace(
      "END:VTODO", f"RELATED-TO;RELTYPE=SIBLING:{parent_uid}\r\nEND:VTODO"
    )
    response = dav.put(
      child_path, content=expanded, headers={"If-Match": before.headers["etag"]}
    )
    assert response.status_code == 204
    _, fields, _ = dav.portal.call(resource_graph, child_path)
    references = [p.relation for p in fields if p.field.link.name == "RELATED-TO"]
    assert len(references) == 2
    assert old_edge.id in {edge.id for edge in references}
    assert {edge.to_block_id for edge in references} == {parent.id}
  finally:
    dav.delete(path)


@pytest.mark.parametrize("lock", [False, True])
def test_dependency_reads_are_batched_and_write_locks_are_ordered(
  dav, application_core_scope, lock
):
  collection_path = create_calendar(dav)
  parent_uid, child_uid, contact_uid = (uuid4().hex for _ in range(3))
  contact_path = f"/caldav/inkcre/contacts/{contact_uid}.vcf"
  try:
    for path, content in (
      (collection_path + "parent.ics", task(parent_uid)),
      (collection_path + "child.ics", task(child_uid, parent_uid)),
      (contact_path, card(contact_uid)),
    ):
      assert (
        dav.put(path, content=content, headers={"If-None-Match": "*"}).status_code == 201
      )

    block_queries = []

    def record_query(  # noqa: PLR0913 - SQLAlchemy event callback signature
      connection, cursor, statement, parameters, context, executemany
    ):
      if statement.startswith("SELECT ") and "FROM inkcre.blocks" in statement:
        block_queries.append(" ".join(statement.split()))

    async def load():
      async with graph_uow(repeatable_read=not lock) as uow:
        graph = DAVGraph(uow)
        await graph.load(lock=lock)
        return graph

    engine = application_core_scope.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record_query)
    try:
      graph = dav.portal.call(load)
    finally:
      event.remove(engine, "before_cursor_execute", record_query)

    assert len(block_queries) == 3
    assert "WHERE inkcre.blocks.id IN (" in block_queries[-1]
    assert ("ORDER BY inkcre.blocks.id FOR UPDATE" in block_queries[-1]) == lock
    collection = graph.collections[collection_path.removeprefix("/caldav/").rstrip("/")]
    parent, child = collection.items["parent.ics"], collection.items["child.ics"]
    reference = next(
      p for p in graph.properties[child.block_id] if p.field.link.name == "RELATED-TO"
    )
    assert reference.relation.to_block_id == parent.block_id
    assert reference.field.value == parent_uid
    contact = graph.collections["inkcre/contacts"].items[f"{contact_uid}.vcf"]
    parsed = vobject.readOne(contact.content.text)
    assert parsed.photo.value == PHOTO
    assert {p.value for p in parsed.tel_list} == {"+8613800000000", "+8613900000000"}
  finally:
    dav.delete(collection_path)
    dav.delete(contact_path)


@pytest.mark.parametrize("target", ["phone", "blob"])
def test_conditional_write_locks_the_actual_semantic_dependency(dav, monkeypatch, target):
  uid = uuid4().hex
  path = f"/caldav/inkcre/contacts/{uid}.vcf"
  assert dav.put(path, content=card(uid), headers={"If-None-Match": "*"}).status_code == 201
  _, fields, blocks = dav.portal.call(resource_graph, path)
  phone = next(p.relation.to_block_id for p in fields if p.field.link.name == "TEL")
  photo = next(
    blocks[p.relation.to_block_id] for p in fields if p.field.link.name == "PHOTO"
  )
  etag = dav.get(path).headers["etag"]
  loaded, resume = Event(), Event()
  prepare_write = DAVGraph.prepare_write

  async def pause(self, method, path, destination):
    await prepare_write(self, method, path, destination)
    if method == "PUT":
      loaded.set()
      await anyio.to_thread.run_sync(resume.wait)

  monkeypatch.setattr(DAVGraph, "prepare_write", pause)
  try:
    with ThreadPoolExecutor(max_workers=1) as pool:
      write = pool.submit(dav.put, path, content=card(uid), headers={"If-Match": etag})
      assert loaded.wait(10)
      try:
        with TestSession() as session:
          session.connection().execute(sqlalchemy.text("SET LOCAL lock_timeout = '150ms'"))
          with pytest.raises(OperationalError) as error:
            if target == "phone":
              session.connection().execute(
                sqlalchemy.update(BlockModel)
                .where(BlockModel.id == phone)
                .values(content="concurrent")
              )
            else:
              pointer = PostgreSQLBlobPointer.model_validate_json(photo.content)
              session.connection().execute(
                sqlalchemy.update(StorageBlobModel)
                .where(sqlmodel.col(StorageBlobModel.id) == pointer.blob_id)
                .values(data=b"concurrent")
              )
          assert getattr(error.value.orig, "sqlstate", None) == "55P03"
          session.rollback()
      finally:
        resume.set()
      assert write.result(10).status_code == 204
  finally:
    resume.set()
    monkeypatch.setattr(DAVGraph, "prepare_write", prepare_write)
    dav.delete(path)


@pytest.mark.parametrize(
  ("legacy_resolver", "current_resolver"),
  [
    (LEGACY_COLLECTION, COLLECTION),
    (LEGACY_CALENDAR, CALENDAR),
    (LEGACY_CONTACT, CONTACT),
  ],
)
def test_startup_promotes_unpublished_v1_only_once(
  dav, monkeypatch, legacy_resolver, current_resolver
):
  path = create_calendar(dav)
  baseline = collection_token(dav, path)
  root = f"inkcre/withdrawn-{uuid4().hex}"
  original_load = DAVGraph.load
  loads = []

  async def count_load(self, *, lock=False):
    loads.append(lock)
    await original_load(self, lock=lock)

  async def seed_legacy():
    if legacy_resolver == LEGACY_COLLECTION:
      content = CollectionContent(path=root, props={"tag": "VCALENDAR"}, published=False)
    elif legacy_resolver == LEGACY_CALENDAR:
      content = ResourceContent(href="unpublished.ics", text=calendar())
    else:
      content = ResourceContent(href="unpublished.vcf", text=card(uuid4().hex))
    async with graph_uow() as uow:
      block = await uow.blocks.create(
        BlockForm(resolver=legacy_resolver, content=content.model_dump_json())
      )
      assert block.id is not None
      return block.id

  async def read_root(block_id):
    async with graph_uow() as uow:
      return await uow.blocks.get(block_id)

  monkeypatch.setattr(DAVGraph, "load", count_load)
  assert dav.portal is not None
  try:
    dav.portal.call(migrate_legacy_graph)
    assert loads == []
    block_id = dav.portal.call(seed_legacy)
    dav.portal.call(migrate_legacy_graph)
    assert loads == [True]
    promoted = dav.portal.call(read_root, block_id)
    assert promoted is not None and promoted.resolver == current_resolver
    if legacy_resolver == LEGACY_COLLECTION:
      assert not CollectionContent.model_validate_json(promoted.content).published
      assert dav.get(f"/caldav/{root}/").status_code == 404
    dav.portal.call(migrate_legacy_graph)
    assert loads == [True]
    assert collection_token(dav, path) == baseline
  finally:
    dav.delete(path)


@pytest.mark.parametrize("trigger", ["startup", "put"])
def test_legacy_promotion_is_atomic_keeps_root_id_and_unknown_fields(
  dav, monkeypatch, trigger
):
  uid, collection_path = uuid4().hex, "inkcre/legacy-" + uuid4().hex
  path = f"/caldav/{collection_path}/"
  new_uid = uuid4().hex

  async def seed():
    async with graph_uow() as uow:
      collection = await uow.blocks.create(
        BlockForm(
          resolver=LEGACY_COLLECTION,
          content='{"path":"' + collection_path + '","props":{"tag":"VADDRESSBOOK"}}',
        )
      )
      root = await uow.blocks.create(
        BlockForm(
          resolver=LEGACY_CONTACT,
          content=ResourceContent(href="legacy.vcf", text=card(uid)).model_dump_json(),
        )
      )
      assert collection.id is not None and root.id is not None
      await uow.relations.create(collection.id, root.id, "member")
      ref = await uow.blocks.create(
        BlockForm(resolver="core.text.v1", content="Legacy reference")
      )
      assert ref.id is not None
      relation = await uow.relations.create(ref.id, root.id, "contact")
      return root.id, relation.id

  root_id, relation_id = dav.portal.call(seed)
  original = DAVGraph._create_value

  async def fail(self, field):
    await original(self, field)
    raise RuntimeError("injected migration failure")

  monkeypatch.setattr(DAVGraph, "_create_value", fail)
  if trigger == "startup":
    with pytest.raises(RuntimeError, match="injected"):
      dav.portal.call(migrate_legacy_graph)
  else:
    result = dav.put(
      path + "new.vcf", content=card(new_uid), headers={"If-None-Match": "*"}
    )
    assert result.status_code == 500
    assert dav.get(path + "new.vcf").status_code == 404

  async def read():
    async with graph_uow() as uow:
      root = await uow.blocks.get(root_id)
      assert await uow.relations.get_by_id(relation_id) is not None
      return root

  assert dav.portal.call(read).resolver == LEGACY_CONTACT
  monkeypatch.setattr(DAVGraph, "_create_value", original)
  if trigger == "startup":
    dav.portal.call(migrate_legacy_graph)
  else:
    result = dav.put(
      path + "new.vcf", content=card(new_uid), headers={"If-None-Match": "*"}
    )
    assert result.status_code == 201
  root = dav.portal.call(read)
  assert root.resolver == CONTACT
  result = dav.get(path + "legacy.vcf")
  assert result.status_code == 200 and "X-UNKNOWN;X-PARAM=kept:retained" in result.text
  assert vobject.readOne(result.text).photo.value == PHOTO
  dav.delete(path)


@pytest.mark.parametrize("condition,status", [({}, 428), ({"If-None-Match": "*"}, 412)])
def test_conflict_snapshot_protects_content_by_default_and_preserves_the_two_originals(
  dav, monkeypatch, condition, status
):
  from joserfc import jwe
  from joserfc.jwk import ECKey
  from extensions.caldav import sync_observation
  from inkcre_core.libs.obsrv.records import ObservationRecord
  from scripts.read_caldav_conflict import read_pair

  events = []
  snapshots = []
  monkeypatch.setattr(sync_observation, "current_observability", lambda: object())
  monkeypatch.setattr(sync_observation, "emit_event", lambda _, attrs: events.append(attrs))
  monkeypatch.setattr(
    sync_observation, "record_event", lambda _, attrs: snapshots.append(attrs)
  )
  key = ECKey.generate_key("P-256")
  path = create_calendar(dav)
  href = path + "conflict.ics"
  original = task(uuid4().hex).replace("Graph task", "private-original")
  try:
    assert dav.put(href, content=original).status_code == 201
    current = dav.get(href)
    note = "private-note" + "中文" * 400
    edit = current.text.replace(
      "END:VTODO", f"DUE:20261023T123400Z\r\nDESCRIPTION:{note}\r\nEND:VTODO"
    )
    assert dav.put(href, content=edit, headers=condition).status_code == status
    assert events[-1]["inkcre.caldav.conflict.description_change"] == "added"
    assert not snapshots
    from types import SimpleNamespace

    runtime = SimpleNamespace(caldav_conflict_privacy=False)
    monkeypatch.setattr(sync_observation, "current_observability", lambda: runtime)
    assert dav.put(href, content=edit, headers=condition).status_code == status
    assert events[-1]["inkcre.caldav.conflict.snapshot"] == "plaintext"
    record = ObservationRecord(
      body="caldav.conflict", attributes=snapshots.pop()
    ).model_dump()
    assert "inkcre.caldav.conflict.jwe" not in record["attributes"]
    assert read_pair(record, None) == {"current": current.content, "request": edit.encode()}
    assert "private" not in repr(events)
    runtime.caldav_conflict_privacy = True
    with TestSession() as session:
      installed = session.get_one(ExtensionModel, "inkcre/caldav")
      installed.config = {**installed.config, "conflict_public_key": key.as_pem().decode()}
      session.commit()
    assert dav.put(href, content=edit, headers=condition).status_code == status
    assert events[-1]["inkcre.caldav.conflict.snapshot"] == "encrypted"
    (snapshot,) = snapshots
    record = ObservationRecord(body="caldav.conflict", attributes=snapshot).model_dump()
    assert read_pair(record, key) == {"current": current.content, "request": edit.encode()}
    record["attributes"]["inkcre.caldav.conflict.request_version"] = "0" * 64
    with pytest.raises(ValueError, match="versions"):
      read_pair(record, key)
    assert snapshot["inkcre.caldav.path_key"] == events[-1]["inkcre.caldav.path_key"]
    assert (
      snapshot["inkcre.caldav.conflict.request_version"]
      == sha256(edit.encode()).hexdigest()
    )
    assert snapshot["inkcre.caldav.conflict.current_version"] == current.headers[
      "etag"
    ].strip('"')
    assert "private" not in repr([snapshots, events])
    assert dav.get(href).content == current.content

    huge = edit.replace(note, "private" * 4000)
    assert dav.put(href, content=huge, headers=condition).status_code == status
    assert events[-1]["inkcre.caldav.conflict.snapshot"] == "too-large"

    def fail(*args, **kwargs):
      raise RuntimeError("private-error")

    monkeypatch.setattr(jwe, "encrypt_compact", fail)
    assert dav.put(href, content=edit, headers=condition).status_code == status
    assert events[-1]["inkcre.caldav.conflict.snapshot"] == "failed"
    assert (
      dav.put(href, content=edit, headers={"If-Match": current.headers["etag"]}).status_code
      == 204
    )
    assert len(snapshots) == 1
    assert "private" not in repr(events)
  finally:
    dav.delete(path)
