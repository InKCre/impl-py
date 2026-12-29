"""HTTP/graph integration protects conditional writes and native DAV round trips."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier
from typing import Any
from uuid import uuid4
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.engine import ASYNC_DB_ENGINE
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.business.info_base.resolver import ResolverManager
from extensions.caldav import Extension
from extensions.caldav.schema import CALENDAR, GraphContent
from tests.extensions.runtime_support import publish_extension

pytestmark = pytest.mark.database

PASSWORD = "caldav-integration-test-" + uuid4().hex


@pytest.fixture
def dav():
  published = publish_extension(
    Extension, {"password": PASSWORD}, persist_config=True, raise_server_exceptions=False
  )
  with published.client as client:
    client.auth = ("inkcre", PASSWORD)
    try:
      yield client
    finally:
      assert client.portal is not None
      client.portal.call(ASYNC_DB_ENGINE.dispose)
      published.unpublish()


def calendar(summary="InKCre 测试"):
  return "\r\n".join(
    [
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//InKCre//DAV integration//EN",
      "BEGIN:VEVENT",
      "UID:inkcre-roundtrip",
      "DTSTART:20261020T010000Z",
      "DTEND:20261020T020000Z",
      "DTSTAMP:20261020T000000Z",
      "RRULE:FREQ=DAILY;COUNT=3",
      f"SUMMARY:{summary}",
      "BEGIN:VALARM",
      "ACTION:DISPLAY",
      "DESCRIPTION:提醒",
      "TRIGGER:-PT15M",
      "END:VALARM",
      "X-INKCRE-TEST:preserved",
      "END:VEVENT",
      "BEGIN:VEVENT",
      "UID:inkcre-roundtrip",
      "RECURRENCE-ID:20261021T010000Z",
      "DTSTART:20261021T030000Z",
      "DTEND:20261021T040000Z",
      "DTSTAMP:20261020T000000Z",
      "SUMMARY:单次例外",
      "END:VEVENT",
      "END:VCALENDAR",
      "",
    ]
  )


def create_calendar(client):
  path = f"/caldav/inkcre/test-{uuid4().hex}/"
  response = client.request("MKCALENDAR", path)
  assert response.status_code == 201, response.text
  return path


@pytest.mark.parametrize("line_ending", ("\r\n", "\n"), ids=("exact", "transformed"))
def test_sync_observation_correlates_real_write_and_multiget(dav, monkeypatch, line_ending):
  from extensions.caldav import sync_observation

  events = []
  monkeypatch.setattr(sync_observation, "current_observability", lambda: object())
  monkeypatch.setattr(sync_observation, "emit_event", lambda _, attrs: events.append(attrs))
  path = create_calendar(dav)
  resource = path + "roundtrip.ics"
  apple = {"User-Agent": "dataaccessd/1.0"}
  exact = line_ending == "\r\n"
  try:
    initial = calendar("initial title")
    created = dav.put(
      resource,
      content=initial.replace("\r\n", line_ending),
      headers={**apple, "If-None-Match": "*"},
    )
    assert created.status_code == 201
    stored = dav.get(resource)
    assert stored.content == initial.encode()
    tag = stored.headers["etag"]
    assert created.headers.get("etag") == (tag if exact else None)

    amended = calendar("new title")
    updated = dav.put(
      resource,
      content=amended.replace("\r\n", line_ending),
      headers={**apple, "If-Match": tag},
    )
    version = sha256(amended.encode()).hexdigest()
    assert updated.status_code == 204
    assert updated.headers.get("etag") == (f'"{version}"' if exact else None)
    report = dav.request(
      "REPORT",
      path,
      headers={"Depth": "1", "User-Agent": "DAVx5/test", "Accept-Encoding": "gzip"},
      content=(
        '<C:calendar-multiget xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:D="DAV:">'
        f"<D:prop><D:getetag/><C:calendar-data/></D:prop><D:href>{resource}</D:href>"
        "</C:calendar-multiget>"
      ),
    )
    assert report.status_code == 207
    assert "new title" in report.text
    create, _, write, read = events
    assert create["inkcre.caldav.put.etag_returned"] is exact
    assert create["inkcre.caldav.version"] == tag.strip('"')
    assert write["inkcre.caldav.client"] == "apple-dav"
    assert write["inkcre.caldav.if_match"] == tag.strip('"')
    assert write["inkcre.caldav.put.etag_returned"] is exact
    assert write["inkcre.caldav.version"] == version
    assert read["inkcre.caldav.client"] == "davx5"
    assert read["inkcre.caldav.delivered_versions"] == [
      f"{write['inkcre.caldav.path_key']}:{write['inkcre.caldav.version']}"
    ]
  finally:
    dav.delete(path)


def collection_token(dav, path):
  request = '<D:propfind xmlns:D="DAV:"><D:prop><D:sync-token/></D:prop></D:propfind>'
  response = dav.request("PROPFIND", path, content=request, headers={"Depth": "0"})
  assert response.status_code == 207, response.text
  token = ET.fromstring(response.content).findtext(".//{DAV:}sync-token")
  assert token
  return token


def sync_request(token=""):
  return (
    '<D:sync-collection xmlns:D="DAV:">'
    f"<D:sync-token>{token}</D:sync-token>"
    "<D:sync-level>1</D:sync-level><D:prop><D:getetag/></D:prop>"
    "</D:sync-collection>"
  )


def sync_report(dav, path, token=""):
  return dav.request("REPORT", path, content=sync_request(token))


def test_sync_observation_links_discovery_reports_and_token_rejections(dav, monkeypatch):
  from extensions.caldav import protocol, sync_observation
  from extensions.caldav.graph import SYNC_PREFIX

  events = []
  monkeypatch.setattr(protocol, "current_observability", lambda: object())
  monkeypatch.setattr(sync_observation, "current_observability", lambda: object())
  monkeypatch.setattr(sync_observation, "emit_event", lambda _, attrs: events.append(attrs))

  path = create_calendar(dav)
  other = create_calendar(dav)
  try:
    discovered = dav.request(
      "PROPFIND",
      "/caldav/inkcre/",
      headers={"Depth": "1"},
      content='<d:propfind xmlns:d="DAV:"><d:prop><d:sync-token/></d:prop></d:propfind>',
    )
    assert discovered.status_code == 207
    token = next(
      entry.findtext(".//{DAV:}sync-token")
      for entry in ET.fromstring(discovered.content)
      if entry.findtext("{DAV:}href") == path
    )
    assert token
    discovery = events[-1]
    assert discovery["http.request.method"] == "PROPFIND"

    with monkeypatch.context() as bounded:
      bounded.setattr(sync_observation, "_MAX_XML", 1)
      assert sync_report(dav, path, " \n ").status_code == 207
    initial = events[-1]
    assert initial["inkcre.caldav.sync"] == "initial"
    collection_key = initial["inkcre.caldav.path_key"]
    [returned_token] = initial["inkcre.caldav.sync.returned_tokens"]
    assert returned_token in discovery["inkcre.caldav.sync.returned_tokens"]

    assert sync_report(dav, path, f" \n{token}\t ").status_code == 207
    incremental = events[-1]
    assert incremental["inkcre.caldav.sync"] == "incremental"
    token_key = incremental["inkcre.caldav.sync.request_token_key"]
    assert returned_token == f"{collection_key}:{token_key}"

    for rejected, reason in (
      (token, "revision-rejected"),
      (SYNC_PREFIX + "private-malformed", "invalid-format"),
      ("private-unrecognized", "unrecognized-prefix"),
    ):
      denial = sync_report(dav, other, rejected)
      assert denial.status_code == 403 and "valid-sync-token" in denial.text
      observation = events[-1]
      assert observation["inkcre.caldav.sync"] == "invalid-token"
      assert observation["inkcre.caldav.sync.rejection_reason"] == reason
      assert observation.get("inkcre.caldav.sync.request_token_key") == (
        token_key if rejected == token else None
      )
      assert "inkcre.caldav.sync.returned_tokens" not in observation
    assert token not in repr(events)
    assert path.removeprefix("/caldav/").rstrip("/") not in repr(events)
    assert other.removeprefix("/caldav/").rstrip("/") not in repr(events)
    assert "private-" not in repr(events)
  finally:
    dav.delete(path)
    dav.delete(other)


def test_sync_across_independent_dav_applications(dav):
  from fastapi import APIRouter, FastAPI
  from httpx import ASGITransport, AsyncClient

  from app.core import CORE, CoreMiddleware
  from extensions.caldav.protocol import register_protocol

  peer = FastAPI()
  peer.add_middleware(CoreMiddleware, core=CORE)
  router = APIRouter(prefix="/caldav")
  register_protocol(router)
  peer.include_router(router)
  path = create_calendar(dav)
  created_href, deleted_href = path + "new.ics", path + "delete.ics"

  def create(href):
    text = calendar().replace("UID:inkcre-roundtrip", f"UID:{uuid4().hex}")
    response = dav.put(href, content=text, headers={"If-None-Match": "*"})
    assert response.status_code == 201, response.text
    return response.headers["etag"]

  async def report_on_peer(token):
    async with AsyncClient(
      transport=ASGITransport(app=peer),
      base_url="http://testserver",
      auth=("inkcre", PASSWORD),
    ) as client:
      return await client.request("REPORT", path, content=sync_request(token))

  try:
    create(path + "unchanged.ics")
    deleted = create(deleted_href)
    original = collection_token(dav, path)
    assert dav.delete(deleted_href, headers={"If-Match": deleted}).is_success
    created = create(created_href)
    assert dav.portal is not None
    response = dav.portal.call(report_on_peer, original)
    assert response.status_code == 207, response.text
    document = ET.fromstring(response.content)
    current = document.findtext("{DAV:}sync-token")
    assert current and current != original
    members = {
      node.findtext("{DAV:}href"): node for node in document.findall("{DAV:}response")
    }
    assert set(members) == {created_href, deleted_href}
    assert members[created_href].findtext(".//{DAV:}getetag") == created
    assert "404" in (members[deleted_href].findtext("{DAV:}status") or "")

    assert dav.delete(created_href, headers={"If-Match": created}).is_success
    response = sync_report(dav, path, current)
    assert response.status_code == 207, response.text
    assert ET.fromstring(response.content).findtext(".//{DAV:}href") == created_href
  finally:
    dav.delete(path)


def test_sync_follows_external_property_edit_and_preserves_prior_tokens(dav):
  from inkcre_core.schemas.info_base.block import BlockModel
  from sqlmodel import select
  from tests.database import TestSession

  path = create_calendar(dav)
  first = path + "first.ics"
  last = path + "last.ics"
  unchanged = path + "unchanged.ics"
  link = f"https://original.invalid/{uuid4().hex}"

  def create(resource, summary):
    text = calendar(summary).replace("UID:inkcre-roundtrip", f"UID:{uuid4().hex}")
    if resource == first:
      text = text.replace("X-INKCRE-TEST:preserved", f"URL:{link}")
    return dav.put(resource, content=text, headers={"If-None-Match": "*"})

  try:
    for resource in (first, unchanged):
      created = create(resource, "original")
      assert created.status_code == 201, created.text
    original_token = collection_token(dav, path)
    with TestSession() as session, session.begin():
      value = session.exec(
        select(BlockModel).where(
          BlockModel.resolver == "core.text.v1", BlockModel.content == link
        )
      ).one()
      value.content = "https://updated.invalid/"
      session.add(value)

    edited = sync_report(dav, path, original_token)
    assert edited.status_code == 207, edited.text
    edited_document = ET.fromstring(edited.content)
    edited_token = edited_document.findtext("{DAV:}sync-token")
    assert edited_token and edited_token != original_token
    assert [node.text for node in edited_document.findall(".//{DAV:}href")] == [first]
    assert edited_document.findtext(".//{DAV:}getetag") == dav.get(first).headers["etag"]

    created = create(last, "new")
    assert created.status_code == 201, created.text
    for token, expected in ((edited_token, {last}), (original_token, {first, last})):
      reply = sync_report(dav, path, token)
      assert reply.status_code == 207, reply.text
      document = ET.fromstring(reply.content)
      assert {node.text for node in document.findall(".//{DAV:}href")} == expected
      current = document.findtext("{DAV:}sync-token")
      assert current and current not in (original_token, edited_token)
  finally:
    dav.delete(path)


def test_sync_token_stays_scoped_to_the_original_collection_path(dav):
  from sqlmodel import col, select

  from extensions.caldav.schema import COLLECTION, CollectionContent
  from inkcre_core.schemas.info_base.block import BlockModel
  from tests.database import TestSession

  path = create_calendar(dav)
  renamed = f"/caldav/inkcre/{uuid4().hex}/"
  try:
    created = dav.put(
      path + "event.ics", content=calendar(), headers={"If-None-Match": "*"}
    )
    assert created.status_code == 201, created.text
    old = collection_token(dav, path)
    with TestSession() as session, session.begin():
      row = session.exec(
        select(BlockModel).where(
          BlockModel.resolver == COLLECTION,
          col(BlockModel.content).contains(path.removeprefix("/caldav/").rstrip("/")),
        )
      ).one()
      value = CollectionContent.model_validate_json(row.content)
      value.path = renamed.removeprefix("/caldav/").rstrip("/")
      row.content = value.model_dump_json()
      session.add(row)

    stale = sync_report(dav, renamed, old)
    assert stale.status_code == 403 and "valid-sync-token" in stale.text
    initial = sync_report(dav, renamed)
    assert initial.status_code == 207, initial.text
    assert ET.fromstring(initial.content).findtext(".//{DAV:}href") == renamed + "event.ics"
  finally:
    dav.delete(renamed)
    dav.delete(path)


def test_sync_concurrent_capture_keeps_both_reports_consistent(dav, monkeypatch):
  import anyio

  from inkcre_core.persistence.info_base.repository import RelationRepository

  path = create_calendar(dav)
  resource = path + "new.ics"
  barrier = Barrier(2, timeout=10)
  capture = RelationRepository._capture_publications
  captures = []

  async def race(self, feed, revisions):
    await anyio.to_thread.run_sync(barrier.wait)
    captured = await capture(self, feed, revisions)
    captures.append(captured)
    return captured

  try:
    old = collection_token(dav, path)
    created = dav.put(resource, content=calendar(), headers={"If-None-Match": "*"})
    assert created.status_code == 201, created.text
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
      patch.setattr(RelationRepository, "_capture_publications", race)
      responses = [pool.submit(sync_report, dav, path, old) for _ in range(2)]
      first, second = [response.result(15) for response in responses]
    assert sorted(captures) == [False, True]
    assert first.status_code == second.status_code == 207
    assert first.content == second.content
    document = ET.fromstring(first.content)
    assert document.findtext(".//{DAV:}href") == resource
    current = document.findtext("{DAV:}sync-token")
    assert current and current != old
    assert dav.delete(resource, headers={"If-Match": created.headers["etag"]}).is_success
    response = sync_report(dav, path, current)
    assert response.status_code == 207, response.text
    assert ET.fromstring(response.content).findtext(".//{DAV:}href") == resource
  finally:
    dav.delete(path)


def test_sync_with_evicted_history_requests_new_baseline(dav, monkeypatch):
  from inkcre_core.persistence.info_base import repository

  monkeypatch.setattr(repository, "_PUBLICATION_HISTORY_LIMIT", 1)
  path, other = create_calendar(dav), create_calendar(dav)
  resource = path + "new.ics"
  try:
    old_token = collection_token(dav, path)
    put = dav.put(resource, content=calendar(), headers={"If-None-Match": "*"})
    assert put.status_code == 201
    current_token = collection_token(dav, path)
    assert old_token != current_token

    stale = sync_report(dav, path, old_token)
    assert stale.status_code == 403 and "valid-sync-token" in stale.text
    initial = sync_report(dav, path)
    assert initial.status_code == 207, initial.text
    document = ET.fromstring(initial.content)
    assert document.findtext("{DAV:}sync-token") == current_token
    assert document.findtext(".//{DAV:}href") == resource
    assert document.findtext(".//{DAV:}getetag") == put.headers["etag"]

    collection_token(dav, other)  # Other collections have independent history.
    same = sync_report(dav, path, current_token)
    assert same.status_code == 207, same.text
    assert not ET.fromstring(same.content).findall("{DAV:}response")
    assert dav.delete(resource, headers={"If-Match": put.headers["etag"]}).is_success
    after_delete = sync_report(dav, path, current_token)
    assert after_delete.status_code == 207, after_delete.text
    assert ET.fromstring(after_delete.content).findtext(".//{DAV:}href") == resource
  finally:
    dav.delete(path)
    dav.delete(other)


def test_collection_discovery_and_empty_sync_skip_resource_loading(dav, monkeypatch):
  from extensions.caldav.graph import DAVGraph
  from inkcre_core.persistence.info_base.repository import RelationRepository

  paths = (create_calendar(dav), create_calendar(dav))
  request = (
    '<D:propfind xmlns:D="DAV:" xmlns:CS="http://calendarserver.org/ns/">'
    "<D:prop><D:sync-token/><D:getetag/><CS:getctag/></D:prop></D:propfind>"
  )
  report = (
    '<D:sync-collection xmlns:D="DAV:"><D:sync-token>{}</D:sync-token>'
    "<D:sync-level>1</D:sync-level><D:prop><D:getetag/></D:prop></D:sync-collection>"
  )
  digests = []
  retained = []
  captured = []
  load_resources = DAVGraph._load_resources
  publication_digests = RelationRepository.publication_digests
  retained_publications = RelationRepository.retained_publications
  capture_publications = RelationRepository._capture_publications

  async def skip_resource_loading(self, objects, *, lock):
    assert not tuple(objects), (
      "Metadata-only requests must leave member bodies in PostgreSQL"
    )
    await load_resources(self, (), lock=lock)

  async def count_digests(self, collection_ids, **options):
    digests.append(set(collection_ids))
    return await publication_digests(self, collection_ids, **options)

  async def count_retained(self, feed, revisions):
    retained.append(revisions)
    return await retained_publications(self, feed, revisions)

  async def count_capture(self, feed, revisions):
    captured.append(revisions)
    return await capture_publications(self, feed, revisions)

  try:
    expected = {}
    for path in paths:
      response = dav.put(
        path + "probe.ics", content=calendar(), headers={"If-None-Match": "*"}
      )
      assert response.status_code == 201, response.text
      expected[path] = response.headers["etag"]

    with monkeypatch.context() as patch:
      patch.setattr(DAVGraph, "_load_resources", skip_resource_loading)
      patch.setattr(RelationRepository, "publication_digests", count_digests)
      patch.setattr(RelationRepository, "retained_publications", count_retained)
      patch.setattr(RelationRepository, "_capture_publications", count_capture)
      response = dav.request(
        "PROPFIND", "/caldav/inkcre/", content=request, headers={"Depth": "1"}
      )
      assert response.status_code == 207, response.text
      members = {
        node.findtext("{DAV:}href"): node
        for node in ET.fromstring(response.content).findall("{DAV:}response")
      }
      assert len(digests) == 1 and len(digests[0]) >= len(paths)
      assert len(retained) == 1 and len(retained[0]) >= len(paths)
      assert len(captured) == 1 and len(captured[0]) >= len(paths)
      repeated = dav.request(
        "PROPFIND", "/caldav/inkcre/", content=request, headers={"Depth": "1"}
      )
      assert repeated.content == response.content
      assert len(retained) == 2 and retained[0] == retained[1]
      assert len(captured) == 1
      tokens = []
      markers = {}
      for path in paths:
        node = members[path]
        marker = node.findtext(".//{DAV:}getetag")
        token = node.findtext(".//{DAV:}sync-token")
        assert marker and token
        markers[path] = marker
        assert node.findtext(".//{http://calendarserver.org/ns/}getctag") == marker
        tokens.append(token)
        empty = dav.request("REPORT", path, content=report.format(token))
        assert empty.status_code == 207 and not ET.fromstring(empty.content).findall(
          "{DAV:}response"
        )

      foreign = dav.request("REPORT", paths[0], content=report.format(tokens[1]))
      assert foreign.status_code == 403 and "valid-sync-token" in foreign.text
      legacy = dav.request(
        "REPORT",
        paths[0],
        content=report.format("https://inkcre.dev/caldav/sync/" + "0" * 64),
      )
      assert legacy.status_code == 403 and "valid-sync-token" in legacy.text

    initial = dav.request("REPORT", paths[0], content=report.format(""))
    assert initial.status_code == 207, initial.text
    document = ET.fromstring(initial.content)
    assert document.findtext("{DAV:}sync-token") == tokens[0]
    assert document.findtext(".//{DAV:}href") == paths[0] + "probe.ics"
    assert document.findtext(".//{DAV:}getetag") == expected[paths[0]]
    assert dav.delete(paths[0], headers={"If-Match": '"stale"'}).status_code == 412
    assert dav.delete(paths[0], headers={"If-Match": markers[paths[0]]}).status_code == 200
  finally:
    for path in paths:
      dav.delete(path)


def test_collection_export_is_shared_by_allprop_get_and_head(dav, monkeypatch):
  from extensions.caldav.storage import DAVCollection

  path = create_calendar(dav)
  resource = path + "export.ics"
  headers = {"Accept-Encoding": "identity"}
  allprop = '<D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'

  def properties(body=allprop):
    response = dav.request("PROPFIND", path, content=body, headers={"Depth": "0"})
    assert response.status_code == 207, response.text
    document = ET.fromstring(response.content)
    return document.findtext(".//{DAV:}getetag"), document.findtext(
      ".//{DAV:}getcontentlength"
    )

  def fail_if_loading_members(collection):
    raise AssertionError(f"Reused export should not load members of {collection.path}")

  try:
    put = dav.put(resource, content=calendar("第一版"), headers={"If-None-Match": "*"})
    assert put.status_code == 201, put.text
    etag, length = properties()
    with monkeypatch.context() as patch:
      patch.setattr(DAVCollection, "get_all", fail_if_loading_members)
      assert properties() == (etag, length)
      request = (
        '<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/><D:getcontentlength/>'
        "</D:prop></D:propfind>"
      )
      assert properties(request) == (etag, length)
      export = dav.get(path, headers=headers)
      assert export.status_code == 200 and "第一版" in export.text
      assert export.headers["etag"] == etag
      assert export.headers["content-length"] == length == str(len(export.content))
      head = dav.head(path, headers=headers)
      assert head.status_code == 200 and not head.content
      assert head.headers["etag"] == etag and head.headers["content-length"] == length

    put = dav.put(
      resource,
      content=calendar("更新后的第二版 🌱"),
      headers={"If-Match": put.headers["etag"]},
    )
    assert put.status_code == 204, put.text
    next_etag, next_length = properties()
    assert next_etag != etag and next_length != length
    latest = dav.get(path, headers=headers)
    assert latest.status_code == 200 and "更新后的第二版 🌱" in latest.text
    assert latest.headers["content-length"] == next_length == str(len(latest.content))
  finally:
    dav.delete(path)


def test_cold_task_listing_reuses_inline_calendar_after_timezone(dav, monkeypatch):
  from extensions.caldav import codec, protocol, sync_observation

  path = create_calendar(dav)
  resource = path + "task.ics"
  task = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//InKCre//test//EN\r\n"
    f"BEGIN:VTODO\r\nUID:{uuid4()}\r\nDTSTAMP:20261020T000000Z\r\n"
    "DUE;TZID=Asia/Shanghai:20261021T080000\r\n"
    "SUMMARY:日程与任务\r\nDESCRIPTION:普通文本\\nBEGIN:VEVENT\r\n"
    "END:VTODO\r\nEND:VCALENDAR\r\n"
  )
  query = (
    '<C:calendar-query xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:D="DAV:">'
    '<D:prop><D:getetag/></D:prop><C:filter><C:comp-filter name="VCALENDAR">'
    '<C:comp-filter name="{}"/></C:comp-filter></C:filter></C:calendar-query>'
  )
  events = []

  def skip_parse(*args, **kwargs):
    raise AssertionError("An inline task listing should not reparse calendar text")

  try:
    created = dav.put(resource, content=task, headers={"If-None-Match": "*"})
    assert created.status_code == 201, created.text
    stored = dav.get(resource)
    assert stored.text.index("BEGIN:VTIMEZONE") < stored.text.index("BEGIN:VTODO")
    expected = {resource: '"' + sha256(stored.content).hexdigest() + '"'}
    assert stored.headers["etag"] == expected[resource]
    with monkeypatch.context() as patch:
      patch.setattr(codec.vobject, "readOne", skip_parse)
      patch.setattr(protocol, "current_observability", lambda: object())
      patch.setattr(sync_observation, "current_observability", lambda: object())
      patch.setattr(sync_observation, "emit_event", lambda _, attrs: events.append(attrs))
      for tag, result, hits in (("VTODO", expected, 0), ("VEVENT", {}, 1)):
        response = dav.request(
          "REPORT", path, content=query.format(tag), headers={"Depth": "1"}
        )
        assert response.status_code == 207, response.text
        assert {
          node.findtext("{DAV:}href"): node.findtext(".//{DAV:}getetag")
          for node in ET.fromstring(response.content).findall("{DAV:}response")
        } == result
        assert events[-1]["inkcre.caldav.cache_hits"] == hits
        assert events[-1]["inkcre.caldav.cache_misses"] == 1 - hits
  finally:
    dav.delete(path)


def test_bulk_reads_recompose_only_changed_resource_versions(dav, monkeypatch):
  from radicale.item import Item

  from extensions.caldav.graph import DAVGraph
  from inkcre_core.persistence.info_base.repository import RelationRepository

  path = create_calendar(dav)
  report = (
    '<C:calendar-query xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:D="DAV:">'
    '<D:prop><D:getetag/></D:prop><C:filter><C:comp-filter name="VCALENDAR">'
    '<C:comp-filter name="VEVENT">{}</C:comp-filter>'
    "</C:comp-filter></C:filter></C:calendar-query>"
  )
  properties = (
    '<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/><D:getlastmodified/>'
    "</D:prop></D:propfind>"
  )
  rebuilt = []
  original_load = DAVGraph._load_resources

  async def record_load(self, objects, *, lock):
    roots = tuple(objects)
    if not lock:
      rebuilt.extend(GraphContent.model_validate_json(root.content).href for root in roots)
    await original_load(self, roots, lock=lock)

  def etags(method, target, body):
    response = dav.request(method, target, content=body, headers={"Depth": "1"})
    assert response.status_code == 207, response.text
    return {
      node.findtext("{DAV:}href"): node.findtext(".//{DAV:}getetag")
      for node in ET.fromstring(response.content).findall("{DAV:}response")
    }

  async def edit_linked_value():
    async with graph_uow() as uow:
      value = await uow.blocks.find_content("core.text.v1", url)
      assert value is not None
      value.content = url + "/updated"
      await uow.blocks.save(value)

  try:
    expected = {}
    url = f"https://example.org/{uuid4().hex}"
    for href in ("plain.ics", "linked.ics"):
      text = calendar().replace("UID:inkcre-roundtrip", f"UID:{href}")
      if href == "linked.ics":
        text = text.replace("X-INKCRE-TEST:preserved\r\n", "").replace(
          "BEGIN:VALARM", f"URL:{url}\r\nBEGIN:VALARM"
        )
      response = dav.put(path + href, content=text, headers={"If-None-Match": "*"})
      assert response.status_code == 201, response.text
      expected[path + href] = response.headers["etag"]

    monkeypatch.setattr(DAVGraph, "_load_resources", record_load)
    assert etags("REPORT", path, report.format("")) == expected
    assert rebuilt == ["linked.ics"]
    rebuilt.clear()

    async def skip_projection(*args, **kwargs):
      raise AssertionError("A partially cached collection must not reload all bodies")

    monkeypatch.setattr(RelationRepository, "inline_publication_values", skip_projection)

    def skip_parse(_self):
      raise AssertionError("A warm component-only REPORT should use cached component names")

    with monkeypatch.context() as patch:
      patch.setattr(Item, "vobject_item", property(skip_parse))
      assert etags("REPORT", path, report.format("")) == expected

    propfind_etags = etags("PROPFIND", path, properties)
    assert {href: propfind_etags[href] for href in expected} == expected
    assert not rebuilt
    assert (
      etags(
        "REPORT",
        path,
        report.format('<C:time-range start="20261021T030000Z" end="20261021T040000Z"/>'),
      )
      == expected
    )
    assert (
      etags(
        "REPORT",
        path,
        report.format('<C:time-range start="20261021T020000Z" end="20261021T025900Z"/>'),
      )
      == {}
    )
    assert not rebuilt

    dav.portal.call(edit_linked_value)
    assert set(etags("REPORT", path, report.format(""))) == set(expected)
    assert rebuilt == ["linked.ics"]
    next_etags = etags("REPORT", path, report.format(""))
    assert next_etags[path + "plain.ics"] == expected[path + "plain.ics"]
    assert next_etags[path + "linked.ics"] != expected[path + "linked.ics"]
    assert dav.get(path + "linked.ics").headers["etag"] == next_etags[path + "linked.ics"]

    calls = []
    original_batch = RelationRepository.max_outgoing_block_updates

    async def record_batch(self, from_ids, content):
      calls.append(from_ids)
      return await original_batch(self, from_ids, content)

    monkeypatch.setattr(RelationRepository, "max_outgoing_block_updates", record_batch)
    discovered = etags("PROPFIND", "/caldav/inkcre/", properties)
    assert path in discovered
    assert len(calls) == 1 and len(calls[0]) > 1
  finally:
    dav.delete(path)


def test_writeback_metadata_does_not_expire_collection_tokens(dav):
  import sqlmodel

  from extensions.caldav.schema import NextcloudResource
  from inkcre_core.schemas.info_base.block import BlockModel
  from tests.database import TestSession

  path = create_calendar(dav)
  uid = uuid4().hex
  try:
    resource = path + "probe.ics"
    put = dav.put(
      resource,
      content=calendar().replace("UID:inkcre-roundtrip", f"UID:{uid}"),
      headers={"If-None-Match": "*"},
    )
    assert put.status_code == 201, put.text
    token = collection_token(dav, path)
    with TestSession() as session, session.begin():
      row = session.exec(
        sqlmodel.select(BlockModel).where(
          BlockModel.resolver == CALENDAR, sqlmodel.col(BlockModel.content).contains(uid)
        )
      ).one()
      graph_content = GraphContent.model_validate_json(row.content)
      graph_content.nextcloud = NextcloudResource(
        collection_path=path.removeprefix("/caldav/").strip("/"),
        collection_url="https://nextcloud.example/calendar/",
        href="probe.ics",
        etag='"remote-version"',
      )
      row.content = graph_content.model_dump_json()
    assert collection_token(dav, path) == token
    assert dav.get(resource).headers["etag"] == put.headers["etag"]
  finally:
    dav.delete(path)


def test_native_roundtrip_graph_conflicts_and_sync_recovery(dav):
  response = dav.request("PROPFIND", "/caldav/", headers={"Depth": "1"})
  assert response.status_code == 207, response.text
  path = create_calendar(dav)
  resource = path + "event.ics"
  try:
    response = dav.put(
      resource, content=calendar().encode(), headers={"If-None-Match": "*"}
    )
    assert response.status_code == 201, response.text
    old_etag = response.headers["etag"]
    stored = dav.get(resource)
    assert stored.status_code == 200
    for fact in (
      "RRULE:FREQ=DAILY;COUNT=3",
      "RECURRENCE-ID:",
      "BEGIN:VALARM",
      "X-INKCRE-TEST:preserved",
      "单次例外",
    ):
      assert fact in stored.text

    async def read_info_base():
      from extensions.caldav.graph import DAVGraph

      async with graph_uow() as uow:
        graph = DAVGraph(uow)
        await graph.load()
        root_id = (
          graph.collections[path.removeprefix("/caldav/").strip("/")]
          .items["event.ics"]
          .block_id
        )
        assert root_id is not None
        root = await uow.blocks.get(root_id)
        assert root is not None
        resolver = ResolverManager.get(root)
        return await resolver.get_label(), await resolver.get_text()

    assert dav.portal is not None
    label, text = dav.portal.call(read_info_base)
    assert "InKCre 测试" in label and "X-INKCRE-TEST:preserved" in text

    barrier = Barrier(2)

    def update(summary):
      barrier.wait()
      return dav.put(
        resource, content=calendar(summary).encode(), headers={"If-Match": old_etag}
      ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
      statuses = list(pool.map(update, ("并发甲", "并发乙")))
    assert sorted(statuses) == [204, 412]
    assert dav.put(resource, content=calendar().encode()).status_code == 428

    report = (
      '<D:sync-collection xmlns:D="DAV:"><D:sync-token/>'
      "<D:sync-level>1</D:sync-level><D:prop><D:getetag/></D:prop>"
      "</D:sync-collection>"
    )
    initial = dav.request("REPORT", path, content=report)
    assert initial.status_code == 207
    token = ET.fromstring(initial.content).findtext("{DAV:}sync-token")
    assert token
    same_report = report.replace("<D:sync-token/>", f"<D:sync-token>{token}</D:sync-token>")
    same = dav.request("REPORT", path, content=same_report)
    assert not ET.fromstring(same.content).findall("{DAV:}response")
    assert dav.delete(
      resource, headers={"If-Match": dav.get(resource).headers["etag"]}
    ).is_success
    delta = dav.request("REPORT", path, content=same_report)
    assert delta.status_code == 207, delta.text
    document = ET.fromstring(delta.content)
    assert document.findtext("{DAV:}sync-token") != token
    assert document.findtext(".//{DAV:}href") == resource
    assert document.findtext(".//{DAV:}status") == "HTTP/1.1 404 Not Found"
    rescan = dav.request("PROPFIND", path, headers={"Depth": "1"})
    assert "event.ics" not in rescan.text
    assert dav.get(resource).status_code == 404
  finally:
    dav.delete(path)


def test_commit_failure_rolls_back_and_never_reports_success(dav):
  path = create_calendar(dav)
  resource = path + "rollback.ics"
  try:
    assert (
      dav.put(
        resource, content=calendar().encode(), headers={"If-None-Match": "*"}
      ).status_code
      == 201
    )
    original = dav.get(resource)

    def fail_commit(session):
      if session.info.get("caldav_test_mutated"):
        raise RuntimeError("injected commit failure")

    def record_write(session, flush_context):
      session.info["caldav_test_mutated"] = True

    event.listen(Session, "after_flush", record_write)
    event.listen(Session, "before_commit", fail_commit)
    try:
      failed = dav.put(
        resource,
        content=calendar("不应保存").encode(),
        headers={"If-Match": original.headers["etag"]},
      )
      assert failed.status_code == 500
    finally:
      event.remove(Session, "after_flush", record_write)
      event.remove(Session, "before_commit", fail_commit)
    restored = dav.get(resource)
    assert restored.text == original.text
    assert restored.headers["etag"] == original.headers["etag"]
  finally:
    dav.delete(path)


def test_tasks_contacts_and_credential_revocation(dav):
  from inkcre_core.schemas.extension import ExtensionModel
  from tests.database import TestSession

  task_path = f"/caldav/inkcre/tasks/{uuid4().hex}.ics"
  contact_path = f"/caldav/inkcre/contacts/{uuid4().hex}.vcf"
  task = "\r\n".join(
    [
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//InKCre//test//EN",
      "BEGIN:VTODO",
      f"UID:{uuid4()}",
      "DTSTAMP:20261020T000000Z",
      "SUMMARY:测试子任务",
      "DUE:20261021T080000Z",
      "RELATED-TO;RELTYPE=PARENT:test-parent",
      "STATUS:COMPLETED",
      "PERCENT-COMPLETE:100",
      "COMPLETED:20261020T090000Z",
      "X-APPLE-SORT-ORDER:42",
      "END:VTODO",
      "END:VCALENDAR",
      "",
    ]
  )
  contact = "\r\n".join(
    [
      "BEGIN:VCARD",
      "VERSION:3.0",
      f"UID:{uuid4()}",
      "FN:InKCre 测试联系人",
      "N:测试;联系人;;;",
      "TEL;TYPE=CELL:+8613800000000",
      "TEL;TYPE=WORK:+8613900000000",
      "EMAIL:caldav-test@example.invalid",
      "ADR;TYPE=HOME:;;测试地址;上海;;;中国",
      "NOTE:保留备注",
      "PHOTO;ENCODING=b;TYPE=PNG:aGVsbG8=",
      "X-INKCRE-TEST:kept",
      "END:VCARD",
      "",
    ]
  )
  try:
    for path, text in ((task_path, task), (contact_path, contact)):
      response = dav.put(path, content=text.encode(), headers={"If-None-Match": "*"})
      assert response.status_code == 201, response.text
    saved_task = dav.get(task_path).text
    assert (
      "STATUS:COMPLETED" in saved_task
      and "RELATED-TO;RELTYPE=PARENT:test-parent" in saved_task
    )
    assert "X-APPLE-SORT-ORDER:42" in saved_task
    saved_contact = dav.get(contact_path).text
    for value in ("+8613800000000", "+8613900000000", "保留备注", "PHOTO", "X-INKCRE-TEST"):
      assert value in saved_contact
    with TestSession() as session:
      installed = session.get(ExtensionModel, "inkcre/caldav")
      assert installed
      installed.config = {"password": None}
      session.add(installed)
      session.commit()
    assert dav.get(task_path).status_code == 401
  finally:
    with TestSession() as session:
      installed = session.get(ExtensionModel, "inkcre/caldav")
      assert installed
      installed.config = {"password": PASSWORD}
      session.add(installed)
      session.commit()
    dav.delete(task_path)
    dav.delete(contact_path)
  Extension.unpublish()
  assert dav.get("/caldav/").status_code == 404


def test_move_rejects_stale_source_and_retains_graph_identity(dav):
  path = create_calendar(dav)
  source, target = path + "source.ics", path + "target.ics"
  try:
    created = dav.put(source, content=calendar().encode(), headers={"If-None-Match": "*"})
    assert created.status_code == 201
    changed = dav.put(
      source,
      content=calendar("新版本").encode(),
      headers={"If-Match": created.headers["etag"]},
    )
    assert changed.status_code == 204
    headers = {
      "Destination": "http://testserver" + target,
      "If-Match": created.headers["etag"],
    }
    assert dav.request("MOVE", source, headers=headers).status_code == 412
    headers["If-Match"] = changed.headers["etag"]
    assert dav.request("MOVE", source, headers=headers).status_code == 201
    assert dav.get(source).status_code == 404
    assert "新版本" in dav.get(target).text
  finally:
    dav.delete(path)


@pytest.mark.parametrize("change", ["move", "insert"])
def test_collection_delete_serializes_direct_peer_membership_writes(
  dav, monkeypatch, change
):
  """Direct graph writes cannot move/add a member under an in-flight DAV deletion."""
  from threading import Event
  import anyio
  import sqlalchemy
  import sqlmodel
  from sqlalchemy.exc import OperationalError

  from inkcre_core.schemas.info_base.block import BlockModel
  from inkcre_core.schemas.info_base.relation import RelationModel
  from extensions.caldav.graph import DAVGraph
  from extensions.caldav.schema import COLLECTION, CollectionContent
  from tests.database import TestSession

  path, other = create_calendar(dav), create_calendar(dav)
  resource = path + "member.ics"
  assert (
    dav.put(
      resource, content=calendar().encode(), headers={"If-None-Match": "*"}
    ).status_code
    == 201
  )
  loaded, resume = Event(), Event()
  prepare_write = DAVGraph.prepare_write

  async def pause_delete(self, method, path, destination):
    await prepare_write(self, method, path, destination)
    if method == "DELETE":
      loaded.set()
      await anyio.to_thread.run_sync(resume.wait)

  monkeypatch.setattr(DAVGraph, "prepare_write", pause_delete)
  try:
    with ThreadPoolExecutor(max_workers=1) as pool:
      deletion = pool.submit(dav.delete, path)
      assert loaded.wait(10)
      try:
        with TestSession() as session:
          collections = {
            CollectionContent.model_validate_json(b.content).path: b.id
            for b in session.exec(
              sqlmodel.select(BlockModel).where(BlockModel.resolver == COLLECTION)
            ).all()
          }
          source_id = collections[path.removeprefix("/caldav/").strip("/")]
          target_id = collections[other.removeprefix("/caldav/").strip("/")]
          assert source_id is not None and target_id is not None
          member = session.exec(
            sqlmodel.select(RelationModel).where(
              RelationModel.from_block_id == source_id, RelationModel.content == "member"
            )
          ).one()
          session.connection().execute(sqlalchemy.text("SET LOCAL lock_timeout = '150ms'"))
          with pytest.raises(OperationalError) as failed:
            if change == "move":
              member.from_block_id = target_id
              session.add(member)
            else:
              item = BlockModel(
                resolver=CALENDAR,
                content=GraphContent(
                  href="new.ics", remainder=calendar("并发新增")
                ).model_dump_json(),
              )
              session.add(item)
              session.flush()
              session.add(
                RelationModel(
                  from_block_id=source_id, to_block_id=item.id, content="member"
                )
              )
            session.flush()
          assert getattr(failed.value.orig, "sqlstate", None) == "55P03"
          session.rollback()
      finally:
        resume.set()
      assert deletion.result(10).is_success
    assert (
      dav.request("PROPFIND", "/caldav/inkcre/", headers={"Depth": "1"}).status_code == 207
    )
  finally:
    resume.set()
    monkeypatch.setattr(DAVGraph, "prepare_write", prepare_write)
    dav.delete(path)
    dav.delete(other)


@pytest.fixture
def nextcloud(dav, monkeypatch, job_execution):
  from types import SimpleNamespace
  from unittest.mock import AsyncMock

  import httpx

  from app.business.extension import EXTENSION_HOST
  from inkcre_core.business.job import JobManager
  from inkcre_core.schemas.extension import ExtensionModel
  from extensions.caldav import writeback
  from extensions.caldav.writeback import NextcloudWriteback
  from tests.database import TestSession

  monkeypatch.setitem(EXTENSION_HOST.running, "inkcre/caldav", object())
  monkeypatch.setenv("INKCRE_NEXTCLOUD_CALDAV_USERNAME", "nextcloud-test")
  monkeypatch.setenv("INKCRE_NEXTCLOUD_CALDAV_PASSWORD", "nextcloud-test-only")
  monkeypatch.setattr(JobManager, "notify_worker", AsyncMock())
  monkeypatch.setattr(writeback, "_RETRY_DELAY_SECONDS", 0)
  remote = "https://nextcloud.invalid/remote.php/dav/calendars/test/original/"
  calls = []
  responses: list[tuple[int, str | None] | Callable[[httpx.Request], httpx.Response]] = []

  def respond(request: httpx.Request) -> httpx.Response:
    calls.append(request)
    assert responses, "An unexpected HTTP request reached Nextcloud"
    response = responses.pop(0)
    if callable(response):
      return response(request)
    status, etag = response
    return httpx.Response(status, headers={"ETag": etag} if etag else {})

  async_client = httpx.AsyncClient
  monkeypatch.setattr(
    httpx,
    "AsyncClient",
    lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs),
  )

  def configure(local=None):
    with TestSession() as session:
      extension = session.get(ExtensionModel, "inkcre/caldav")
      assert extension is not None
      config: dict[str, Any] = {"password": PASSWORD}
      if local:
        config["nextcloud_writeback"] = {"collections": {local: remote}}
      extension.config = config
      session.commit()

  def jobs():
    assert dav.portal is not None
    rows, _ = dav.portal.call(
      lambda: JobManager.list_jobs(limit=100, type_=NextcloudWriteback.type)
    )
    return rows

  def run(job):
    assert dav.portal is not None and job.id is not None
    assert dav.portal.call(JobManager.run, job.id)
    result = dav.portal.call(JobManager.get, job.id)
    assert result is not None
    return result

  return SimpleNamespace(
    remote=remote, configure=configure, calls=calls, responses=responses, jobs=jobs, run=run
  )


def test_nextcloud_updates_use_original_href_and_chain_strong_etags(dav, nextcloud):
  import httpx

  from extensions.caldav.graph import DAVGraph, migrate_legacy_graph
  from extensions.caldav.schema import NextcloudResource
  from inkcre_core.schemas.job import JobStatus

  path = create_calendar(dav)
  local = path.removeprefix("/caldav/").strip("/")
  href = "original@nextcloud.ics"
  resource = path + href
  try:
    count = len(nextcloud.jobs())
    assert (
      dav.put(resource, content=calendar(), headers={"If-None-Match": "*"}).status_code
      == 201
    )
    assert len(nextcloud.jobs()) == count
    assert not nextcloud.calls

    async def seed():
      async with graph_uow() as uow:
        graph = DAVGraph(uow)
        await graph.load()
        block_id = graph.collections[local].items[href].block_id
        assert block_id is not None
        root = await uow.blocks.get(block_id)
        assert root is not None
        envelope = GraphContent.model_validate_json(root.content)
        envelope.nextcloud = NextcloudResource(
          collection_path=local, collection_url=nextcloud.remote, href=href, etag='"origin"'
        )
        await uow.blocks.edit_block(
          block_id, content=envelope.model_dump_json(exclude_none=True)
        )

    assert dav.portal is not None
    dav.portal.call(seed)
    nextcloud.configure(local)
    dav.portal.call(migrate_legacy_graph)
    assert len(nextcloud.jobs()) == count

    def edit(summary):
      response = dav.put(
        resource,
        content=calendar(summary),
        headers={"If-Match": dav.get(resource).headers["etag"]},
      )
      assert response.status_code == 204, response.text
      job = nextcloud.jobs()[0]
      assert job.status == JobStatus.PENDING
      return job

    first = edit("first")
    nextcloud.responses.append((204, '"after-first"'))
    result = nextcloud.run(first)
    assert result.status == JobStatus.FINISHED
    assert result.state == {"result": "applied", "etag": '"after-first"'}
    assert nextcloud.calls[0].url.raw_path.endswith(b"/original/original@nextcloud.ics")
    assert nextcloud.calls[0].headers["if-match"] == '"origin"'
    assert "UID:inkcre-roundtrip" in nextcloud.calls[0].content.decode()

    count = len(nextcloud.jobs())
    renamed = path + "renamed.ics"
    moved = dav.request(
      "MOVE",
      resource,
      headers={"Destination": renamed, "If-Match": dav.get(resource).headers["etag"]},
    )
    assert moved.is_success, moved.text
    assert dav.get(resource).status_code == 404
    assert len(nextcloud.jobs()) == count
    resource = renamed
    intermediate = edit("intermediate")
    final = edit("final")
    assert len(nextcloud.calls) == 1
    assert nextcloud.run(intermediate).state == {"result": "superseded"}
    nextcloud.responses.append((412, None))
    conflict = nextcloud.run(final)
    assert conflict.status == JobStatus.FAILED
    assert conflict.state["result"] == "conflict"
    assert nextcloud.calls[1].headers["if-match"] == '"after-first"'
    assert nextcloud.calls[1].url == nextcloud.calls[0].url
    assert "SUMMARY:final" in nextcloud.calls[1].content.decode()
    assert "SUMMARY:final" in dav.get(resource).text

    nextcloud.responses.append(
      lambda _: httpx.Response(200, headers={"ETag": '"independent"'}, content=b"other")
    )
    blocked = nextcloud.run(edit("local after conflict"))
    assert blocked.status == JobStatus.FAILED
    assert blocked.state["result"] == "conflict"
    assert [request.method for request in nextcloud.calls] == ["PUT", "PUT", "GET"]
    count = len(nextcloud.jobs())
    assert dav.delete(
      resource, headers={"If-Match": dav.get(resource).headers["etag"]}
    ).is_success
    assert len(nextcloud.jobs()) == count
  finally:
    dav.delete(path)


def test_nextcloud_creates_conditionally_after_atomic_dav_commit(dav, nextcloud):
  path = create_calendar(dav)
  local = path.removeprefix("/caldav/").strip("/")
  resource = path + "new.ics"
  nextcloud.configure(local)
  try:
    count = len(nextcloud.jobs())

    def fail_after_flush(session, _flush_context):
      session.info["writeback_dirty"] = True

    def fail_commit(session):
      if session.info.get("writeback_dirty"):
        raise RuntimeError("injected failure after flushing graph and writeback")

    event.listen(Session, "after_flush", fail_after_flush)
    event.listen(Session, "before_commit", fail_commit)
    try:
      failed = dav.put(resource, content=calendar(), headers={"If-None-Match": "*"})
      assert failed.status_code == 500
    finally:
      event.remove(Session, "after_flush", fail_after_flush)
      event.remove(Session, "before_commit", fail_commit)
    assert dav.get(resource).status_code == 404
    assert len(nextcloud.jobs()) == count
    assert not nextcloud.calls

    created = dav.put(resource, content=calendar(), headers={"If-None-Match": "*"})
    assert created.status_code == 201
    assert len(nextcloud.jobs()) == count + 1
    assert not nextcloud.calls
    nextcloud.responses.append((201, '"new-remote"'))
    result = nextcloud.run(nextcloud.jobs()[0])
    assert result.state == {"result": "applied", "etag": '"new-remote"'}
    assert nextcloud.calls[0].headers["if-none-match"] == "*"
    assert "if-match" not in nextcloud.calls[0].headers
    repeated = dav.put(
      resource, content=calendar(), headers={"If-Match": created.headers["etag"]}
    )
    assert repeated.status_code == 204
    assert len(nextcloud.jobs()) == count + 1
    assert len(nextcloud.calls) == 1
  finally:
    dav.delete(path)


def test_nextcloud_missing_put_etag_requires_verified_readback(dav, nextcloud):
  import httpx

  from inkcre_core.schemas.job import JobStatus

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "verify.ics"
  try:

    def readback(request):
      assert request.method == "GET"
      return httpx.Response(
        200, headers={"ETag": '"verified"'}, content=nextcloud.calls[0].content
      )

    assert (
      dav.put(resource, content=calendar(), headers={"If-None-Match": "*"}).status_code
      == 201
    )
    nextcloud.responses.extend([(201, None), readback])
    assert nextcloud.run(nextcloud.jobs()[0]).state == {
      "result": "applied",
      "etag": '"verified"',
    }
    assert nextcloud.calls[0].url == nextcloud.calls[1].url
    assert [request.method for request in nextcloud.calls] == ["PUT", "GET"]

    assert (
      dav.put(
        resource,
        content=calendar("next version"),
        headers={"If-Match": dav.get(resource).headers["etag"]},
      ).status_code
      == 204
    )
    nextcloud.responses.extend(
      [
        (204, None),
        lambda _: httpx.Response(200, headers={"ETag": '"someone-else"'}, content=b"other"),
      ]
    )
    failed = nextcloud.run(nextcloud.jobs()[0])
    assert failed.status == JobStatus.FAILED
    assert failed.state["result"] == "missing_etag"
    assert nextcloud.calls[2].headers["if-match"] == '"verified"'
  finally:
    dav.delete(path)


def edit_nextcloud(dav, nextcloud, resource, summary):
  current = dav.get(resource)
  headers = (
    {"If-Match": current.headers["etag"]} if current.is_success else {"If-None-Match": "*"}
  )
  content = calendar(summary).replace(
    "UID:inkcre-roundtrip", f"UID:{resource.rsplit('/', 1)[-1]}"
  )
  updated = dav.put(resource, content=content, headers=headers)
  assert updated.is_success, updated.text
  return nextcloud.jobs()[0]


def unavailable_readback(request):
  import httpx

  assert request.method == "GET"
  raise httpx.ConnectError("injected readback outage")


@pytest.mark.parametrize("create", [False, True], ids=["update", "create"])
def test_nextcloud_retries_current_write_after_reading_the_original_version(
  dav, nextcloud, create
):
  import httpx

  from inkcre_core.schemas.job import JobStatus

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "transient.ics"
  conditional_header = "if-none-match" if create else "if-match"
  expected_validator = "*" if create else '"initial"'
  try:
    if not create:
      initial = edit_nextcloud(dav, nextcloud, resource, "initial")
      nextcloud.responses.append((201, '"initial"'))
      assert nextcloud.run(initial).state["result"] == "applied"
    start = len(nextcloud.calls)

    def failed_put(request):
      assert request.headers[conditional_header] == expected_validator
      if create:
        raise httpx.ConnectError("injected before send")
      return httpx.Response(503)

    def readback(request):
      assert request.method == "GET"
      if create:
        return httpx.Response(404)
      return httpx.Response(
        200, headers={"ETag": '"initial"'}, content=nextcloud.calls[0].content
      )

    job = edit_nextcloud(dav, nextcloud, resource, "retry this edit")
    nextcloud.responses.extend([failed_put, readback, (204, '"retried"')])
    finished = nextcloud.run(job)
    assert finished.status == JobStatus.FINISHED
    assert finished.state == {"result": "applied", "etag": '"retried"'}
    first, checked, retry = nextcloud.calls[start:]
    assert [first.method, checked.method, retry.method] == ["PUT", "GET", "PUT"]
    assert first.url == checked.url == retry.url
    assert retry.headers[conditional_header] == expected_validator
    assert retry.content == first.content
  finally:
    dav.delete(path)


@pytest.mark.parametrize("landed", [False, True], ids=["independent", "landed"])
def test_nextcloud_reconciles_ambiguous_timeout_without_a_second_put(
  dav, nextcloud, landed
):
  import httpx

  from inkcre_core.schemas.job import JobStatus

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "timeout.ics"
  try:
    initial = edit_nextcloud(dav, nextcloud, resource, "initial")
    nextcloud.responses.append((201, '"initial"'))
    assert nextcloud.run(initial).state["result"] == "applied"

    def timeout(_):
      raise httpx.ReadTimeout("injected lost response")

    def readback(_):
      content = nextcloud.calls[1].content if landed else calendar("someone else").encode()
      return httpx.Response(200, headers={"ETag": '"new"'}, content=content)

    job = edit_nextcloud(dav, nextcloud, resource, "local edit")
    nextcloud.responses.extend([timeout, readback])
    outcome = nextcloud.run(job)
    assert [call.method for call in nextcloud.calls] == ["PUT", "PUT", "GET"]
    if landed:
      assert outcome.status == JobStatus.FINISHED
      assert outcome.state == {"result": "applied", "etag": '"new"'}
    else:
      assert outcome.status == JobStatus.FAILED
      assert outcome.state["result"] == "conflict"
      assert outcome.state["reason"] == "unexpected_remote_version"
  finally:
    dav.delete(path)


@pytest.mark.parametrize(
  ("put_landed", "gateway_error"),
  [(False, False), (True, False), (False, True), (True, True)],
)
def test_nextcloud_recovers_latest_edited_version(
  dav, nextcloud, put_landed, gateway_error
):
  import httpx

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "recovery.ics"
  try:
    initial = edit_nextcloud(dav, nextcloud, resource, "initial")
    nextcloud.responses.append((201, '"initial"'))
    assert nextcloud.run(initial).state["result"] == "applied"

    def failed_put(request):
      assert request.method == "PUT"
      assert request.headers["if-match"] == '"initial"'
      if gateway_error:
        return httpx.Response(502)
      if put_landed:
        raise httpx.ReadTimeout("injected lost response")
      raise httpx.ConnectError("injected before send")

    uncertain = edit_nextcloud(dav, nextcloud, resource, "uncertain")
    nextcloud.responses.extend([failed_put, unavailable_readback])
    failed = nextcloud.run(uncertain)
    assert failed.state["result"] == ("http_error" if gateway_error else "transport_error")
    assert failed.state["base_etag"] == '"initial"'
    uncertain_request = nextcloud.calls[1]
    if put_landed:
      previous_etag, previous_content = '"uncertain"', uncertain_request.content
    else:
      previous_etag, previous_content = '"initial"', nextcloud.calls[0].content

    def read_remote(request):
      assert request.method == "GET"
      assert request.url == uncertain_request.url
      return httpx.Response(200, headers={"ETag": previous_etag}, content=previous_content)

    def guarded_put(request):
      assert request.method == "PUT"
      assert request.headers["if-match"] == previous_etag
      assert b"SUMMARY:latest" in request.content
      return httpx.Response(204, headers={"ETag": '"latest"'})

    skipped = edit_nextcloud(dav, nextcloud, resource, "superseded")
    latest = edit_nextcloud(dav, nextcloud, resource, "latest")
    assert nextcloud.run(skipped).state == {"result": "superseded"}
    nextcloud.responses.extend([unavailable_readback, read_remote, guarded_put])
    assert nextcloud.run(latest).state == {"result": "applied", "etag": '"latest"'}
    assert [call.method for call in nextcloud.calls] == [
      "PUT",
      "PUT",
      "GET",
      "GET",
      "GET",
      "PUT",
    ]

    later = edit_nextcloud(dav, nextcloud, resource, "later")
    nextcloud.responses.append((204, '"later"'))
    assert nextcloud.run(later).state["result"] == "applied"
    assert nextcloud.calls[-1].headers["if-match"] == '"latest"'
  finally:
    dav.delete(path)


@pytest.mark.parametrize("remote", ["independent", "weak_etag", "removed", "race"])
def test_nextcloud_recovery_requires_a_safe_remote_version(dav, nextcloud, remote):
  import httpx

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "conflict.ics"
  try:
    initial = edit_nextcloud(dav, nextcloud, resource, "initial")
    nextcloud.responses.append((201, '"initial"'))
    assert nextcloud.run(initial).state["result"] == "applied"
    initial_body = nextcloud.calls[-1].content

    def lost_response(_):
      raise httpx.ReadTimeout("injected lost response")

    uncertain = edit_nextcloud(dav, nextcloud, resource, "uncertain")
    nextcloud.responses.extend([lost_response, unavailable_readback])
    assert nextcloud.run(uncertain).state["result"] == "transport_error"

    def read_remote(request):
      assert request.method == "GET"
      if remote == "independent":
        return httpx.Response(
          200, headers={"ETag": '"someone-else"'}, content=calendar("independent")
        )
      if remote == "weak_etag":
        return httpx.Response(200, headers={"ETag": 'W/"initial"'}, content=initial_body)
      if remote == "removed":
        return httpx.Response(404)
      return httpx.Response(200, headers={"ETag": '"initial"'}, content=initial_body)

    latest = edit_nextcloud(dav, nextcloud, resource, "latest")
    nextcloud.responses.append(read_remote)
    if remote == "race":

      def lost_precondition(request):
        assert request.method == "PUT"
        assert request.headers["if-match"] == '"initial"'
        return httpx.Response(412)

      nextcloud.responses.append(lost_precondition)
    failed = nextcloud.run(latest)
    assert failed.state["result"] == (
      "recovery_unverified" if remote == "weak_etag" else "conflict"
    )
    assert (
      failed.state.get("reason")
      == {
        "independent": "unexpected_remote_version",
        "weak_etag": "missing_strong_etag",
        "removed": "remote_missing",
        "race": None,
      }[remote]
    )
    assert [call.method for call in nextcloud.calls[3:]] == (
      ["GET", "PUT"] if remote == "race" else ["GET"]
    )
    assert "SUMMARY:latest" in dav.get(resource).text

    unrelated = edit_nextcloud(dav, nextcloud, path + "unrelated.ics", "unrelated")
    nextcloud.responses.append((201, '"unrelated"'))
    assert nextcloud.run(unrelated).state["result"] == "applied"
  finally:
    dav.delete(path)


@pytest.mark.parametrize("legacy_blocked", [False, True])
def test_nextcloud_operator_retry_preserves_history_and_avoids_duplicate_put(
  dav, nextcloud, monkeypatch, legacy_blocked
):
  import httpx

  from extensions.caldav.writeback import NextcloudWriteback, retry_writeback
  from inkcre_core.schemas.job import JobModel
  from tests.database import TestSession

  path = create_calendar(dav)
  local = path.removeprefix("/caldav/").strip("/")
  resource = path + "imported.ics"
  assert dav.portal is not None
  try:
    initial_content = calendar("original").replace(
      "UID:inkcre-roundtrip", "UID:imported.ics"
    )
    assert dav.put(
      resource, content=initial_content, headers={"If-None-Match": "*"}
    ).is_success
    from extensions.caldav.graph import DAVGraph
    from extensions.caldav.schema import NextcloudResource

    async def seed_imported_binding():
      async with graph_uow() as uow:
        graph = DAVGraph(uow)
        await graph.load()
        block_id = graph.collections[local].items["imported.ics"].block_id
        assert block_id is not None
        block = await uow.blocks.get(block_id)
        assert block is not None
        envelope = GraphContent.model_validate_json(block.content)
        envelope.nextcloud = NextcloudResource(
          collection_url=nextcloud.remote,
          collection_path=local,
          href="imported.ics",
          etag='"imported"',
        )
        await uow.blocks.edit_block(
          block_id, content=envelope.model_dump_json(exclude_none=True)
        )

    dav.portal.call(seed_imported_binding)
    nextcloud.configure(local)

    def lost_response(request):
      assert request.method == "PUT"
      assert request.headers["if-match"] == '"imported"'
      raise httpx.ReadTimeout("injected lost response")

    initial = edit_nextcloud(dav, nextcloud, resource, "uncertain")
    nextcloud.responses.extend([lost_response, unavailable_readback])
    failed = nextcloud.run(initial)
    assert failed.state["result"] == "transport_error"
    assert initial.parameters["predecessor_id"] is None
    assert initial.id is not None

    # Older workers kept no base validator and blocked every successor.
    with TestSession() as session:
      row = session.get(JobModel, initial.id)
      assert row is not None
      row.state = {key: value for key, value in row.state.items() if key != "base_etag"}
      session.commit()

    previous = initial
    if legacy_blocked:

      async def old_worker(job, _parameters, _etag):
        job.state = {"result": "blocked"}
        raise ValueError("Previous Nextcloud writeback requires reconciliation")

      with monkeypatch.context() as old:
        old.setattr(NextcloudWriteback, "predecessor_version", old_worker)
        for summary in ("previously blocked", "latest blocked"):
          previous = edit_nextcloud(dav, nextcloud, resource, summary)
          assert nextcloud.run(previous).state["result"] == "blocked"

    assert previous.id is not None
    replay = dav.portal.call(retry_writeback, previous.id)
    assert replay is not None
    assert dav.portal.call(retry_writeback, previous.id) is None
    retry = nextcloud.jobs()[0]
    assert retry.id == replay
    assert retry.parameters["predecessor_id"] == previous.id

    def read_remote(request):
      assert request.method == "GET"
      observed = initial_content.encode() if legacy_blocked else nextcloud.calls[0].content
      etag = '"imported"' if legacy_blocked else '"uncertain"'
      return httpx.Response(200, headers={"ETag": etag}, content=observed)

    def write_latest(request):
      assert request.method == "PUT"
      assert request.headers["if-match"] == '"imported"'
      assert b"SUMMARY:latest blocked" in request.content
      return httpx.Response(204, headers={"ETag": '"latest"'})

    nextcloud.responses.append(read_remote)
    if legacy_blocked:
      nextcloud.responses.append(write_latest)
    assert nextcloud.run(retry).state == {
      "result": "applied",
      "etag": '"latest"' if legacy_blocked else '"uncertain"',
    }
    assert dav.portal.call(retry_writeback, previous.id) is None
    assert dav.portal.call(retry_writeback, replay) is None
    assert [call.method for call in nextcloud.calls] == (
      ["PUT", "GET", "GET", "PUT"] if legacy_blocked else ["PUT", "GET", "GET"]
    )
    history = {job.id: job.state["result"] for job in nextcloud.jobs() if job.state}
    assert history[initial.id] == "transport_error"
    if legacy_blocked:
      assert history[previous.id] == "blocked"
  finally:
    dav.delete(path)


def test_nextcloud_recognizes_manually_resolved_legacy_conflict(
  dav, nextcloud, monkeypatch
):
  import httpx

  from extensions.caldav.writeback import NextcloudWriteback, retry_writeback

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "reconciled.ics"
  assert dav.portal is not None
  try:
    initial = edit_nextcloud(dav, nextcloud, resource, "initial")
    nextcloud.responses.append((201, '"initial"'))
    assert nextcloud.run(initial).state["result"] == "applied"

    conflict = edit_nextcloud(dav, nextcloud, resource, "conflict")
    nextcloud.responses.append((412, None))
    assert nextcloud.run(conflict).state["result"] == "conflict"

    async def old_worker(job, _parameters, _etag):
      job.state = {"result": "blocked"}
      raise ValueError("Previous Nextcloud writeback requires reconciliation")

    with monkeypatch.context() as old:
      old.setattr(NextcloudWriteback, "predecessor_version", old_worker)
      blocked = edit_nextcloud(dav, nextcloud, resource, "latest")
      assert nextcloud.run(blocked).state["result"] == "blocked"
    assert blocked.id is not None
    failed_replay = dav.portal.call(retry_writeback, blocked.id)
    assert failed_replay is not None
    nextcloud.responses.append(
      lambda _: httpx.Response(
        200, headers={"ETag": '"initial"'}, content=nextcloud.calls[0].content
      )
    )
    assert nextcloud.run(nextcloud.jobs()[0]).state["result"] == "conflict"
    assert [call.method for call in nextcloud.calls] == ["PUT", "PUT", "GET"]

    replay = dav.portal.call(retry_writeback, failed_replay)
    assert replay is not None
    resolved = dav.get(resource).content
    nextcloud.responses.append(
      lambda _: httpx.Response(200, headers={"ETag": '"resolved"'}, content=resolved)
    )
    assert nextcloud.run(nextcloud.jobs()[0]).state == {
      "result": "applied",
      "etag": '"resolved"',
    }
    assert [call.method for call in nextcloud.calls] == ["PUT", "PUT", "GET", "GET"]

    later = edit_nextcloud(dav, nextcloud, resource, "later")
    nextcloud.responses.append((204, '"later"'))
    assert nextcloud.run(later).state["result"] == "applied"
    assert nextcloud.calls[-1].headers["if-match"] == '"resolved"'
  finally:
    dav.delete(path)


def test_nextcloud_never_forwards_source_credentials_on_redirect(dav, nextcloud):
  import httpx

  from inkcre_core.schemas.job import JobStatus

  path = create_calendar(dav)
  nextcloud.configure(path.removeprefix("/caldav/").strip("/"))
  resource = path + "redirect.ics"
  try:
    assert (
      dav.put(resource, content=calendar(), headers={"If-None-Match": "*"}).status_code
      == 201
    )
    nextcloud.responses.append(
      lambda _: httpx.Response(
        307, headers={"Location": "https://unbound.invalid/other.ics"}
      )
    )
    failed = nextcloud.run(nextcloud.jobs()[0])
    assert failed.status == JobStatus.FAILED
    assert failed.state["result"] == "http_error"
    assert failed.state["http_status"] == 307
    assert len(nextcloud.calls) == 1
    request = nextcloud.calls[0]
    assert request.url.host == "nextcloud.invalid"
    assert request.headers["authorization"].startswith("Basic ")
  finally:
    dav.delete(path)


def test_reports_and_sync_follow_cross_collection_move(dav):
  source, destination, unrelated = (create_calendar(dav) for _ in range(3))
  source_item = source + "same.ics"
  destination_item = destination + "same.ics"
  unrelated_item = unrelated + "same.ics"

  try:
    for path, summary in (
      (source_item, "moving"),
      (destination_item, "overwritten"),
      (unrelated_item, "unrelated"),
    ):
      response = dav.put(path, content=calendar(summary), headers={"If-None-Match": "*"})
      assert response.status_code == 201, response.text
    token_by_path = {}
    for path in (source, destination, unrelated):
      initial = sync_report(dav, path)
      assert initial.status_code == 207, initial.text
      token_by_path[path] = ET.fromstring(initial.content).findtext("{DAV:}sync-token")
      assert token_by_path[path]
    etag = dav.get(source_item).headers["etag"]
    moved = dav.request(
      "MOVE",
      source_item,
      headers={
        "Destination": "http://testserver" + destination_item,
        "If-Match": etag,
        "Overwrite": "T",
      },
    )
    assert moved.status_code == 204, moved.text
    assert dav.get(source_item).status_code == 404
    assert dav.get(destination_item).headers["etag"] == etag
    assert "unrelated" in dav.get(unrelated_item).text

    removed = sync_report(dav, source, token_by_path[source])
    assert removed.status_code == 207, removed.text
    removed_document = ET.fromstring(removed.content)
    assert removed_document.findtext(".//{DAV:}href") == source_item
    assert removed_document.findtext(".//{DAV:}status") == "HTTP/1.1 404 Not Found"
    replaced = sync_report(dav, destination, token_by_path[destination])
    assert replaced.status_code == 207, replaced.text
    replaced_document = ET.fromstring(replaced.content)
    assert replaced_document.findtext(".//{DAV:}href") == destination_item
    assert replaced_document.findtext(".//{DAV:}getetag") == etag
    foreign = sync_report(dav, destination, token_by_path[source])
    assert foreign.status_code == 403 and "valid-sync-token" in foreign.text
    unchanged = sync_report(dav, unrelated, token_by_path[unrelated])
    assert unchanged.status_code == 207
    assert not ET.fromstring(unchanged.content).findall("{DAV:}response")

    multiget = dav.request(
      "REPORT",
      destination,
      content=(
        '<C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
        f"<D:href>{destination_item}</D:href>"
        f"<D:href>{destination}missing.ics</D:href>"
        f"<D:href>{unrelated_item}</D:href>"
        "</C:calendar-multiget>"
      ),
    )
    assert multiget.status_code == 207, multiget.text
    root = ET.fromstring(multiget.content)
    for item in root.findall("{DAV:}response"):
      href = item.findtext("{DAV:}href")
      if href == destination_item:
        assert item.findtext(".//{DAV:}getetag") == etag
        data = item.findtext(".//{urn:ietf:params:xml:ns:caldav}calendar-data")
        assert data and "moving" in data
      else:
        assert item.findtext(".//{DAV:}getetag") is None
    assert root.findtext(".//{DAV:}getetag") == etag
    assert "unrelated" not in multiget.text
  finally:
    for path in (source, destination, unrelated):
      dav.delete(path)


def test_reads_use_committed_snapshot_while_put_is_uncommitted(dav, monkeypatch):
  from threading import Event
  import anyio

  from extensions.caldav.graph import DAVGraph

  path, other = create_calendar(dav), create_calendar(dav)
  resource = path + "event.ics"
  saved, commit = Event(), Event()
  original_save = DAVGraph.save

  async def pause_before_commit(self):
    await original_save(self)
    saved.set()
    assert await anyio.to_thread.run_sync(commit.wait, 20)

  try:
    created = dav.put(
      resource, content=calendar("committed"), headers={"If-None-Match": "*"}
    )
    assert created.status_code == 201, created.text
    etag = created.headers["etag"]

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
      patch.setattr(DAVGraph, "save", pause_before_commit)
      writer = pool.submit(
        dav.put, resource, content=calendar("pending"), headers={"If-Match": etag}
      )
      try:
        assert saved.wait(10)
        discovery = pool.submit(dav.request, "PROPFIND", other, headers={"Depth": "1"})
        assert discovery.result(5).status_code == 207
        response = pool.submit(dav.get, resource).result(5)
        assert response.status_code == 200
        assert response.headers["etag"] == etag
        assert "SUMMARY:committed" in response.text
      finally:
        commit.set()
      updated = writer.result(10)
    assert updated.status_code == 204, updated.text
    current = dav.get(resource)
    assert current.status_code == 200
    assert etag != current.headers["etag"] == updated.headers["etag"]
    assert "SUMMARY:pending" in current.text
  finally:
    dav.delete(path)
    dav.delete(other)


def test_propfind_renders_sync_token_in_discovery_snapshot(dav, monkeypatch):
  import radicale.app.propfind
  import sqlmodel

  from inkcre_core.schemas.info_base.block import BlockModel
  from tests.database import TestSession

  path = create_calendar(dav)
  uid = uuid4().hex
  initial_text = calendar("before-snapshot").replace("UID:inkcre-roundtrip", f"UID:{uid}")
  try:
    created = dav.put(
      path + "event.ics", content=initial_text, headers={"If-None-Match": "*"}
    )
    assert created.status_code == 201, created.text
    request = '<D:propfind xmlns:D="DAV:"><D:prop><D:sync-token/></D:prop></D:propfind>'
    original = dav.request("PROPFIND", path, content=request, headers={"Depth": "0"})
    assert original.status_code == 207
    token = ET.fromstring(original.content).findtext(".//{DAV:}sync-token")
    assert token
    render = radicale.app.propfind.xml_propfind

    def edit_before_render(*args, **kwargs):
      with TestSession() as session, session.begin():
        block = session.exec(
          sqlmodel.select(BlockModel).where(
            BlockModel.resolver == CALENDAR, sqlmodel.col(BlockModel.content).contains(uid)
          )
        ).one()
        content = GraphContent.model_validate_json(block.content)
        content.remainder = content.remainder.replace("before-snapshot", "after-snapshot")
        block.content = content.model_dump_json(exclude_none=True)
        session.add(block)
      return render(*args, **kwargs)

    with monkeypatch.context() as patch:
      patch.setattr(radicale.app.propfind, "xml_propfind", edit_before_render)
      response = dav.request("PROPFIND", path, content=request, headers={"Depth": "0"})
    assert response.status_code == 207, response.text
    assert ET.fromstring(response.content).findtext(".//{DAV:}sync-token") == token

    refreshed = dav.request("PROPFIND", path, content=request, headers={"Depth": "0"})
    assert refreshed.status_code == 207
    current = ET.fromstring(refreshed.content).findtext(".//{DAV:}sync-token")
    assert current and current != token
  finally:
    dav.delete(path)


def test_local_import_previews_splits_creates_and_skips_existing_uid(dav, tmp_path, capsys):
  from scripts.import_dav import create, inspect_collection, load_resources, run

  path = create_calendar(dav)
  url = str(dav.base_url).rstrip("/") + path
  first_uid, second_uid, conflict_uid = (uuid4().hex for _ in range(3))
  original = calendar("First import").replace("inkcre-roundtrip", first_uid)
  separate = calendar("Already on server").replace("inkcre-roundtrip", second_uid)
  conflict = calendar("Local candidate").replace("inkcre-roundtrip", conflict_uid)
  source = tmp_path / "calendar.ics"
  # One exported calendar contains multiple UID groups and recurring exceptions.
  source.write_text(
    original.replace("END:VCALENDAR\r\n", "")
    + "".join(
      body[body.index("BEGIN:VEVENT") :].replace("END:VCALENDAR\r\n", "")
      for body in (separate, conflict)
    )
    + "END:VCALENDAR\r\n"
  )
  resources = load_resources([source])
  assert len(resources) == 3
  first = next(resource for resource in resources if resource.uid == first_uid)
  assert first.content.count(b"BEGIN:VEVENT") == 2
  try:
    before = inspect_collection(dav, url)
    for href, body in (
      ("old-filename.ics", separate),
      ("conflicting.ics", conflict.replace("Local candidate", "Remote edit")),
    ):
      assert (
        dav.put(path + href, content=body, headers={"If-None-Match": "*"}).status_code
        == 201
      )
    # A UID may have appeared under a different href since inspection.
    raced = next(resource for resource in resources if resource.uid == second_uid)
    assert create(dav, before, raced)[0] == "conflict"
    assert dav.get(path + raced.href).status_code == 404
    token = collection_token(dav, path)
    assert run(dav, url, resources, apply=False) == 1
    preview = capsys.readouterr().out
    assert "conflict=1, create=1, skip=1" in preview
    assert collection_token(dav, path) == token
    assert dav.get(path + first.href).status_code == 404
    assert run(dav, url, resources, apply=True) == 1
    assert "conflict=1, created=1, skip=1" in capsys.readouterr().out
    stored = dav.get(path + first.href)
    assert stored.status_code == 200
    assert first_uid in stored.text
    assert "RECURRENCE-ID:20261021T010000Z" in stored.text
    assert "Remote edit" in dav.get(path + "conflicting.ics").text
    token = collection_token(dav, path)
    assert run(dav, url, resources, apply=True) == 1
    assert "conflict=1, skip=2" in capsys.readouterr().out
    assert collection_token(dav, path) == token
  finally:
    dav.delete(path)


def test_local_import_contacts_and_completed_related_tasks(dav, tmp_path, capsys):
  from scripts.import_dav import load_resources, run

  assert dav.request("PROPFIND", "/caldav/", headers={"Depth": "1"}).status_code == 207
  parent_uid, child_uid, contact_uid = (uuid4().hex for _ in range(3))
  task_wire = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//InKCre//Test//EN\r\n"
    "BEGIN:VTODO\r\n"
    f"UID:{parent_uid}\r\nDTSTAMP:20261020T000000Z\r\nSUMMARY:Parent\r\nEND:VTODO\r\n"
    "BEGIN:VTODO\r\n"
    f"UID:{child_uid}\r\nDTSTAMP:20261020T000000Z\r\nSUMMARY:Child\r\n"
    f"RELATED-TO;RELTYPE=PARENT:{parent_uid}\r\n"
    "STATUS:COMPLETED\r\nCOMPLETED:20261020T090000Z\r\nPERCENT-COMPLETE:100\r\n"
    "END:VTODO\r\nEND:VCALENDAR\r\n"
  )
  contact_wire = (
    "BEGIN:VCARD\r\nVERSION:3.0\r\n"
    f"UID:{contact_uid}\r\nFN:测试联系人\r\nN:测试;联系人;;;\r\n"
    "EMAIL:synthetic@example.invalid\r\nPHOTO;ENCODING=b;TYPE=PNG:aGVsbG8=\r\n"
    "END:VCARD\r\n"
  )
  paths = [
    ("tasks", tmp_path / "tasks.ics", task_wire),
    ("contacts", tmp_path / "contacts.vcf", contact_wire),
  ]
  for kind, source, wire in paths:
    source.write_text(wire)
    resources = load_resources([source])
    path = f"/caldav/inkcre/{kind}/"
    url = str(dav.base_url).rstrip("/") + path
    try:
      assert run(dav, url, resources, apply=False) == 0
      assert f"create={len(resources)}" in capsys.readouterr().out
      assert run(dav, url, resources, apply=True) == 0
      assert f"created={len(resources)}" in capsys.readouterr().out
      assert run(dav, url, resources, apply=True) == 0
      assert f"skip={len(resources)}" in capsys.readouterr().out
      stored = {resource.uid: dav.get(path + resource.href).text for resource in resources}
      if kind == "tasks":
        assert f"RELATED-TO;RELTYPE=PARENT:{parent_uid}" in stored[child_uid]
        assert "COMPLETED:20261020T090000Z" in stored[child_uid]
      else:
        assert "PHOTO;ENCODING=b;TYPE=PNG:aGVsbG8=" in stored[contact_uid]
    finally:
      for resource in resources:
        dav.delete(path + resource.href)
