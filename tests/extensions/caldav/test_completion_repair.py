"""Repair a rejected mobile completion against the latest DAV resource."""

from uuid import uuid4
import xml.etree.ElementTree as ET

import pytest

from tests.extensions.caldav.test_dav_graph import (
  collection_token,
  create_calendar,
  dav as dav,
  nextcloud as nextcloud,
  sync_report,
)
from tests.extensions.caldav.test_semantic_graph import task

pytestmark = pytest.mark.database

COMPLETION = {"completed_at": "2026-12-14T07:32:11Z"}


@pytest.fixture
def collection(dav):
  path = create_calendar(dav)
  try:
    yield path
  finally:
    dav.delete(path)


def create(dav, href, body):
  response = dav.put(href, content=body, headers={"If-None-Match": "*"})
  assert response.status_code == 201, response.text
  return dav.get(href).headers["etag"]


def test_repair_after_apple_edit_preserves_current_task_and_syncs(dav, collection):
  href = collection + "mobile.ics"
  uid = uuid4().hex
  body = task(uid).replace(
    "END:VTODO",
    "STATUS:IN-PROCESS\r\nPERCENT-COMPLETE:40\r\nDESCRIPTION:Keep this note\r\n"
    "DUE:20261214T080000Z\r\nX-APPLE-SORT-ORDER:10\r\n"
    "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER;RELATED=END:-PT15M\r\n"
    "DESCRIPTION:Reminder\r\nACKNOWLEDGED:20261214T070000Z\r\nEND:VALARM\r\nEND:VTODO",
  )
  old = create(dav, href, body)
  apple = dav.put(
    href,
    content=body.replace("ORDER:10", "ORDER:11").replace("T070000Z", "T073000Z"),
    headers={"If-Match": old, "User-Agent": "dataaccessd/1.0"},
  )
  assert apple.status_code == 204
  mobile = body.replace("IN-PROCESS", "COMPLETED").replace(
    "PERCENT-COMPLETE:40", "PERCENT-COMPLETE:100\r\nCOMPLETED:20261214T073211Z"
  )
  stale = dav.put(
    href, content=mobile, headers={"If-Match": old, "User-Agent": "DAVx5/test"}
  )
  assert stale.status_code == 412
  assert dav.patch(href, json=COMPLETION, headers={"If-Match": old}).status_code == 412

  current = dav.get(href)
  assert current.headers["etag"] != old
  assert "STATUS:IN-PROCESS" in current.text
  token = collection_token(dav, collection)
  headers = {"If-Match": current.headers["etag"]}
  repaired = dav.patch(href, json=COMPLETION, headers=headers)
  assert repaired.status_code == 204, repaired.text
  etag = repaired.headers["etag"]
  assert etag != current.headers["etag"]
  assert dav.patch(href, json=COMPLETION, headers=headers).status_code == 412
  saved = dav.get(href)
  assert saved.headers["etag"] == etag
  lines = saved.text.splitlines()
  fields = ("STATUS:", "PERCENT-COMPLETE:", "COMPLETED:")
  assert sorted(line for line in lines if line.startswith(fields)) == [
    "COMPLETED:20261214T073211Z",
    "PERCENT-COMPLETE:100",
    "STATUS:COMPLETED",
  ]
  assert {
    f"UID:{uid}",
    "SUMMARY:Graph task",
    "DESCRIPTION:Keep this note",
    "DUE:20261214T080000Z",
    "X-APPLE-SORT-ORDER:11",
    "BEGIN:VALARM",
    "DESCRIPTION:Reminder",
    "ACKNOWLEDGED:20261214T073000Z",
  }.issubset(lines)
  report = sync_report(dav, collection, token)
  assert report.status_code == 207
  document = ET.fromstring(report.content)
  assert [node.text for node in document.findall(".//{DAV:}href")] == [href]
  assert document.findtext(".//{DAV:}getetag") == etag
  assert document.findtext("{DAV:}sync-token") == collection_token(dav, collection) != token


def test_repair_open_task_then_correct_completion_time(dav, collection):
  href = collection + "open.ics"
  old = create(dav, href, task(uuid4().hex))
  first = dav.patch(href, json=COMPLETION, headers={"If-Match": old})
  assert first.status_code == 204, first.text
  assert "COMPLETED:20261214T073211Z" in dav.get(href).text
  corrected = dav.patch(
    href,
    json={"completed_at": "2026-12-14T15:31:00+08:00"},
    headers={"If-Match": first.headers["etag"]},
  )
  assert corrected.status_code == 204, corrected.text
  saved = dav.get(href)
  assert saved.headers["etag"] == corrected.headers["etag"] != first.headers["etag"]
  assert [line for line in saved.text.splitlines() if line.startswith("COMPLETED:")] == [
    "COMPLETED:20261214T073100Z"
  ]


def test_repair_requires_auth_current_version_and_exact_payload(dav, collection):
  href = collection + "protected.ics"
  etag = create(dav, href, task(uuid4().hex))
  token = collection_token(dav, collection)
  headers = {"If-Match": etag}
  denied = dav.patch(href, json=COMPLETION, headers=headers, auth=None)
  assert denied.status_code == 401 and denied.headers["WWW-Authenticate"].startswith(
    "Basic"
  )
  missing = collection + "missing.ics"
  assert dav.patch(missing, json=COMPLETION, headers=headers).status_code == 404
  assert dav.get(missing).status_code == 404
  other = href.replace("/inkcre/", "/another/")
  assert dav.patch(other, json=COMPLETION, headers=headers).status_code in (403, 404)
  assert dav.patch(href, json=COMPLETION).status_code == 428
  for invalid in ("*", "W/" + etag, f'{etag}, "other"'):
    rejected = dav.patch(href, json=COMPLETION, headers={"If-Match": invalid})
    assert rejected.status_code == 400, invalid
  wrong_type = dav.patch(
    href, json=COMPLETION, headers={**headers, "Content-Type": "text/plain"}
  )
  assert wrong_type.status_code == 415
  for invalid_body in (
    {},
    {**COMPLETION, "summary": "replace"},
    {"completed_at": "2026-12-14T07:32:11"},
    {"completed_at": "2026-12-14T07:32:11.123Z"},
    {"completed_at": 1797233531},
  ):
    rejected = dav.patch(href, json=invalid_body, headers=headers)
    assert rejected.status_code == 422, invalid_body
  assert dav.get(href).headers["etag"] == etag
  assert collection_token(dav, collection) == token


@pytest.mark.parametrize(
  "field",
  [
    "STATUS:CANCELLED",
    "DTSTART:20261214T070000Z\r\nRRULE:FREQ=DAILY;COUNT=3",
    "ORGANIZER:mailto:owner@example.org",
    "ATTENDEE:mailto:guest@example.org",
    None,
  ],
  ids=["cancelled", "recurring", "organizer", "attendee", "event"],
)
def test_repair_rejects_unsupported_resources(dav, collection, field):
  href = collection + "unsupported.ics"
  body = task(uuid4().hex)
  if field:
    body = body.replace("END:VTODO", f"{field}\r\nEND:VTODO")
  else:
    body = body.replace("VTODO", "VEVENT").replace(
      "END:VEVENT", "DTSTART:20261214T070000Z\r\nEND:VEVENT"
    )
  etag = create(dav, href, body)
  response = dav.patch(href, json=COMPLETION, headers={"If-Match": etag})
  assert response.status_code == 409, response.text
  assert dav.get(href).headers["etag"] == etag


def test_repair_queues_only_the_committed_version_for_nextcloud(dav, collection, nextcloud):
  nextcloud.configure(collection.removeprefix("/caldav/").strip("/"))
  href = collection + "linked.ics"
  etag = create(dav, href, task(uuid4().hex))
  nextcloud.responses.append((201, '"remote-1"'))
  nextcloud.run(nextcloud.jobs()[0])
  before = len(nextcloud.jobs())
  headers = {"If-Match": etag}
  assert dav.patch(href, json=COMPLETION, headers=headers).status_code == 204
  assert dav.patch(href, json=COMPLETION, headers=headers).status_code == 412
  jobs = nextcloud.jobs()
  assert len(jobs) == before + 1
  nextcloud.responses.append((204, '"remote-2"'))
  nextcloud.run(jobs[0])
  assert nextcloud.calls[-1].headers["if-match"] == '"remote-1"'
  saved = dav.get(href)
  assert nextcloud.calls[-1].content == saved.content
  same = dav.patch(href, json=COMPLETION, headers={"If-Match": saved.headers["etag"]})
  assert same.status_code == 204 and same.headers["etag"] == saved.headers["etag"]
  assert len(nextcloud.jobs()) == len(jobs)


def test_producer_and_explicit_default_scale_do_not_invalidate_the_mobile_copy(
  dav, collection
):
  href = collection + "same-task.ics"
  original = task(uuid4().hex)
  etag = create(dav, href, original)
  current = dav.get(href)
  saved = current.text.replace(
    "PRODID:-//InKCre//test//EN", "PRODID:-//example//writer//EN\r\nCALSCALE:GREGORIAN"
  )
  assert saved != current.text
  token = collection_token(dav, collection)
  assert dav.put(href, content=saved, headers={"If-Match": etag}).status_code == 204
  assert dav.get(href).content == current.content
  changes = sync_report(dav, collection, token)
  assert changes.status_code == 207
  assert ET.fromstring(changes.content).findtext(".//{DAV:}getetag") == etag
  assert dav.patch(href, json=COMPLETION, headers={"If-Match": etag}).status_code == 204
