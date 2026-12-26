from pathlib import Path

import httpx
import pytest

from scripts.import_dav import (
  Collection,
  ImportProblem,
  collection_url,
  create,
  inspect_collection,
  load_resources,
  member_url,
  plan,
)


def document(*components):
  return "\n".join(
    [
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//InKCre//Import test//EN",
      *components,
      "END:VCALENDAR",
      "",
    ]
  )


def event(uid, *, summary="Example", recurrence=""):
  return "\n".join(
    [
      "BEGIN:VEVENT",
      f"UID:{uid}",
      "DTSTAMP:20261001T010000Z",
      "DTSTART:20261001T010000Z",
      "DTEND:20261001T020000Z",
      recurrence,
      f"SUMMARY:{summary}",
      "END:VEVENT",
    ]
  )


def card(uid, *, extra=""):
  return "\n".join(
    [
      "BEGIN:VCARD",
      "VERSION:3.0",
      f"UID:{uid}",
      "FN:示例",
      "N:示例;;;;",
      extra,
      "END:VCARD",
      "",
    ]
  )


def test_partition_and_merge_vdir_without_losing_recurrence(tmp_path: Path):
  (tmp_path / "export.ics").write_text(document(event("series"), event("other")))
  nested = tmp_path / "nested"
  nested.mkdir()
  (nested / "occurrence.ics").write_text(
    document(
      event("series", recurrence="RECURRENCE-ID:20261002T010000Z", summary="Exception")
    )
  )
  (nested / "contacts.vcf").write_text(card("contact-1") + card("contact-2"))
  (nested / "displayname").write_text("not a resource")
  result = {resource.uid: resource for resource in load_resources([tmp_path])}
  assert set(result) == {"series", "other", "contact-1", "contact-2"}
  assert result["series"].content.count(b"BEGIN:VEVENT") == 2
  assert b"RECURRENCE-ID:20261002T010000Z" in result["series"].content
  assert b"UID:series" in result["series"].content
  assert result["contact-1"].href.endswith(".vcf")


def test_reject_links_before_reading_a_vdir(tmp_path: Path):
  source = tmp_path / "book"
  source.mkdir()
  outside = tmp_path / "other.vcf"
  outside.write_text(card("other"))
  link = source / "contact.vcf"
  link.symlink_to(outside)
  for path in (source, link):
    with pytest.raises(ImportProblem, match="symbolic link"):
      load_resources([path])


def test_reject_conflicting_source_identity_and_parser_loss(tmp_path: Path):
  path = tmp_path / "cards.vcf"
  path.write_text(card("duplicate") + card("duplicate", extra="NOTE:Different"))
  with pytest.raises(ImportProblem, match="same UID"):
    load_resources([path])
  path.write_text(card("x", extra="PHOTO:data:image/png;base64,YQ=="))
  with pytest.raises(ImportProblem, match="change resource content"):
    load_resources([path])
  path.write_text(card(""))
  with pytest.raises(ImportProblem, match="native UID"):
    load_resources([path])


def test_plan_detects_old_href_and_preserves_conflicting_native_uid(tmp_path: Path):
  path = tmp_path / "event.ics"
  path.write_text(document(event("same")))
  resource = load_resources([path])[0]
  collection = Collection(
    "https://example.invalid/caldav/inkcre/calendar/",
    {"VEVENT"},
    {"same": [resource]},
    {"old-name.ics"},
  )
  assert plan(resource, collection)[0] == "skip"
  path.write_text(document(event("same", summary="Different")))
  changed = load_resources([path])[0]
  assert plan(changed, collection)[0] == "conflict"
  collection.resources.clear()
  collection.hrefs.add(resource.href)
  assert plan(resource, collection)[0] == "conflict"
  collection.hrefs.clear()
  assert plan(resource, collection)[0] == "create"
  collection.kinds = {"VTODO"}
  assert plan(resource, collection)[0] == "conflict"


@pytest.mark.parametrize(
  "value",
  [
    "http://example.invalid/caldav/inkcre/calendar/",
    "https://inkcre:secret@example.invalid/caldav/inkcre/calendar/",
    "https://example.invalid/caldav/inkcre/calendar/?secret=value",
    "https://example.invalid/caldav/inkcre/",
    "https://example.invalid/caldav/inkcre/../calendar/",
  ],
)
def test_reject_unsafe_collection_url(value):
  with pytest.raises(ImportProblem):
    collection_url(value)


@pytest.mark.parametrize(
  "href",
  [
    "https://other.invalid/caldav/inkcre/calendar/x.ics",
    "/caldav/inkcre/other/x.ics",
    "nested/x.ics",
    "%2f.ics",
  ],
)
def test_reject_untrusted_member_href(href):
  with pytest.raises(ImportProblem):
    member_url("https://example.invalid/caldav/inkcre/calendar/", href)


def test_conflicting_conditional_put_never_retries_with_overwrite(tmp_path: Path):
  path = tmp_path / "event.ics"
  path.write_text(document(event("race")))
  resource = load_resources([path])[0]
  collection = Collection(
    "https://example.invalid/caldav/inkcre/calendar/", {"VEVENT"}, {}, set()
  )
  requests = []

  def handler(request):
    requests.append(request)
    assert request.headers["If-None-Match"] == "*"
    assert request.method == "PUT"
    assert request.content == resource.content
    return httpx.Response(412)

  with httpx.Client(transport=httpx.MockTransport(handler)) as client:
    assert create(client, collection, resource)[0] == "conflict"
  assert len(requests) == 1


def test_inspection_does_not_follow_foreign_href():
  requests = []

  def handler(request):
    requests.append(request)
    return httpx.Response(
      207,
      content=(
        '<D:multistatus xmlns:D="DAV:"><D:response>'
        "<D:href>https://other.invalid/caldav/inkcre/calendar/x.ics</D:href>"
        "</D:response></D:multistatus>"
      ),
    )

  with httpx.Client(transport=httpx.MockTransport(handler)) as client:
    with pytest.raises(ImportProblem, match="origin"):
      inspect_collection(client, "https://example.invalid/caldav/inkcre/calendar/")
  assert len(requests) == 1


def test_preserve_timezones_folding_and_all_day_events(tmp_path: Path):
  path = tmp_path / "mixed.ics"
  zone = "\n".join(
    [
      "BEGIN:VTIMEZONE",
      "TZID:Asia/Shanghai",
      "BEGIN:STANDARD",
      "DTSTART:19700101T000000",
      "TZOFFSETFROM:+0800",
      "TZOFFSETTO:+0800",
      "TZNAME:CST",
      "END:STANDARD",
      "END:VTIMEZONE",
    ]
  )
  timed = (
    event("local", summary="折行\n 文本")
    .replace("DTSTART:20261001T010000Z", "DTSTART;TZID=Asia/Shanghai:20261001T010000")
    .replace("DTEND:20261001T020000Z", "DTEND;TZID=Asia/Shanghai:20261001T020000")
  )
  all_day = (
    event("day")
    .replace("DTSTART:20261001T010000Z", "DTSTART;VALUE=DATE:20261001")
    .replace("DTEND:20261001T020000Z", "DTEND;VALUE=DATE:20261002")
  )
  path.write_text(document(zone, timed, all_day))
  resources = {resource.uid: resource for resource in load_resources([path])}
  assert b"TZID:Asia/Shanghai" in resources["local"].content
  assert "SUMMARY:折行文本" in resources["local"].content.decode()
  assert b"DTSTART;VALUE=DATE:20261001" in resources["day"].content
