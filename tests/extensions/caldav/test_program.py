from contextlib import contextmanager
import json
from uuid import uuid4

import pytest
import sqlmodel

from app.engine import ASYNC_DB_ENGINE
from extensions.caldav import Extension
from extensions.caldav.program import mailbox
from extensions.caldav.schema import (
  CALENDAR,
  CONTACT,
  MEMBER,
  PROPERTY_PREFIX,
  PropertyLink,
)
from inkcre_core.persistence.info_base.repository import BlockRepository
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from tests.database import TestSession
from tests.extension_program.harness import ACTION, QUERY, serve_extension
from tests.extensions.runtime_support import publish_extension


NAME = "inkcre/caldav"


def card(uid, name, email):
  return "\r\n".join(
    [
      "BEGIN:VCARD",
      "VERSION:3.0",
      f"UID:{uid}",
      f"FN:{name}",
      "N:测试;;;;",
      f"EMAIL;TYPE=HOME:{email}",
      "PHOTO;ENCODING=b;TYPE=PNG:aGVsbG8=",
      "END:VCARD",
      "",
    ]
  )


def event(uid, email, organizer):
  return "\r\n".join(
    [
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//InKCre//Program test//EN",
      "BEGIN:VTIMEZONE",
      "TZID:Asia/Shanghai",
      "BEGIN:STANDARD",
      "DTSTART:19700101T000000",
      "TZOFFSETFROM:+0800",
      "TZOFFSETTO:+0800",
      "TZNAME:CST",
      "END:STANDARD",
      "END:VTIMEZONE",
      "BEGIN:VEVENT",
      f"UID:{uid}",
      "DTSTAMP:20261020T000000Z",
      "DTSTART;TZID=Asia/Shanghai:20261021T090000",
      "DTEND;TZID=Asia/Shanghai:20261021T100000",
      "RRULE:FREQ=DAILY;COUNT=2",
      "SUMMARY:会议",
      f"ORGANIZER:mailto:{organizer}",
      f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{email}",
      "END:VEVENT",
      "BEGIN:VEVENT",
      f"UID:{uid}",
      "RECURRENCE-ID;TZID=Asia/Shanghai:20261022T090000",
      "DTSTAMP:20261020T000000Z",
      "DTSTART;TZID=Asia/Shanghai:20261022T110000",
      "DTEND;TZID=Asia/Shanghai:20261022T120000",
      "SUMMARY:例外",
      f"ATTENDEE;PARTSTAT=DECLINED:mailto:{email}",
      "END:VEVENT",
      "END:VCALENDAR",
      "",
    ]
  )


@contextmanager
def dav_client(password):
  published = publish_extension(Extension, {"password": password}, persist_config=True)
  try:
    with published.client as dav:
      dav.auth = ("inkcre", password)
      try:
        yield dav
      finally:
        assert dav.portal is not None
        dav.portal.call(ASYNC_DB_ENGINE.dispose)
  finally:
    published.unpublish()


def find_resource(resolver, uid):
  with TestSession() as session:
    root = session.exec(
      sqlmodel.select(BlockModel).where(
        BlockModel.resolver == resolver,
        sqlmodel.col(BlockModel.content).contains(uid),
      )
    ).one()
    assert root.id is not None
    owner = session.exec(
      sqlmodel.select(RelationModel).where(
        RelationModel.to_ == root.id,
        RelationModel.content == MEMBER,
      )
    ).one()
    return root.id, owner.from_


def test_mailbox_normalization_preserves_local_part():
  assert mailbox("Local@EXAMPLE.INVALID") == "Local@example.invalid"
  assert mailbox("Local@例子.测试") == "Local@xn--fsqu00a.xn--0zwm56d"
  assert mailbox("mailto:Local%2Btag@EXAMPLE.INVALID") == "Local+tag@example.invalid"
  assert mailbox("Local@[IPv6:ABCD::1]") == "Local@[ipv6:abcd::1]"
  assert mailbox("mailto:local@example.invalid?subject=foo") is None
  assert mailbox("Local@example.invalid") != mailbox("local@example.invalid")


@pytest.mark.database
def test_mcp_contacts_and_invitations_are_authorized_bounded_and_fact_only(
  async_runner, monkeypatch
):
  marker = uuid4().hex
  email = f"contact-{marker}@example.invalid"
  organizer = f"organizer-{marker}@example.invalid"
  domain_variant = email.replace("@example.invalid", "@EXAMPLE.INVALID")
  contact_uid, detached_uid, event_uid, deleted_event_uid = (uuid4().hex for _ in range(4))
  password = uuid4().hex
  active_card_path = f"/caldav/inkcre/contacts/{contact_uid}.vcf"
  removed_card_path = f"/caldav/inkcre/contacts/{detached_uid}.vcf"
  calendar_path = f"/caldav/inkcre/query-{marker}/"
  active_event_path = calendar_path + "active.ics"
  removed_event_path = calendar_path + "removed.ics"
  with dav_client(password) as dav:
    assert dav.request("PROPFIND", "/caldav/", headers={"Depth": "1"}).status_code == 207
    assert dav.request("MKCALENDAR", calendar_path).status_code == 201
    for path, wire in (
      (active_card_path, card(contact_uid, "测试身份", email)),
      (removed_card_path, card(detached_uid, "已归档身份", email)),
      (active_event_path, event(event_uid, email, organizer)),
      (removed_event_path, event(deleted_event_uid, email, organizer)),
    ):
      assert dav.put(path, content=wire, headers={"If-None-Match": "*"}).status_code == 201
    contact_id, addressbook_id = find_resource(CONTACT, contact_uid)
    removed_contact_id, _ = find_resource(CONTACT, detached_uid)
    event_id, calendar_id = find_resource(CALENDAR, event_uid)
    removed_event_id, _ = find_resource(CALENDAR, deleted_event_uid)
    assert dav.delete(removed_card_path).status_code == 200
    assert dav.delete(removed_event_path).status_code == 200

  with TestSession() as session:
    assert session.get(BlockModel, removed_contact_id) is not None
    assert session.get(BlockModel, removed_event_id) is not None
    outgoing = session.exec(
      sqlmodel.select(RelationModel).where(
        RelationModel.from_ == contact_id,
        sqlmodel.col(RelationModel.content).startswith(PROPERTY_PREFIX),
      )
    ).all()
    photo_ids = {
      link.to_
      for link in outgoing
      if PropertyLink.from_relation(link.content).name == "PHOTO"
    }
    assert photo_ids

  requested_ids = set()
  original_get_many = BlockRepository.get_many

  async def spy(self, block_ids, **kwargs):
    requested_ids.update(block_ids)
    return await original_get_many(self, block_ids, **kwargs)

  async def journey(patch):
    async with serve_extension(patch, NAME) as mcp:
      assert not set(await mcp.tools()) & {QUERY, ACTION}
      assert (await mcp.query(f'caldav_contacts({{"contact":{contact_id}}})', error=True))[
        "kind"
      ] == "permission_denied"
      mcp.grant(write=False)
      guide = await mcp.query('help("caldav")')
      assert "def caldav_contacts(" in guide and "def caldav_invitations(" in guide
      direct = await mcp.query(f'caldav_contacts({{"contact":{contact_id}}})')
      assert direct == {
        "contacts": [
          {
            "block": contact_id,
            "collection": addressbook_id,
            "addressbook": "inkcre/contacts",
            "name": "测试身份",
            "emails": [email],
          }
        ],
        "next": None,
        "complete": True,
        "scanned": 1,
        "omitted": [],
      }
      partial = await mcp.query(
        f'caldav_contacts({{"contact":{contact_id},"name":"测试"}})'
      )
      assert partial["contacts"] == []
      wrong_case = {"contact": contact_id, "email": email.upper()}
      assert (await mcp.query(f"caldav_contacts({wrong_case!r})"))["contacts"] == []
      archived = await mcp.query(f'caldav_contacts({{"contact":{removed_contact_id}}})')
      assert archived["contacts"] == [] and archived["complete"]

      def call(name, args):
        return f"caldav_{name}({args!r})"

      matched = []
      args = {
        "email": domain_variant,
        "name": "测试身份",
        "collection": addressbook_id,
        "limit": 2,
      }
      for _ in range(100):
        page = await mcp.query(call("contacts", args))
        assert page["scanned"] <= 2 and not page["omitted"]
        matched.extend(page["contacts"])
        if page["complete"]:
          assert page["next"] is None
          break
        assert page["next"] is not None
        args["after"] = page["next"]
      else:
        pytest.fail("contacts pagination did not finish")
      assert matched == direct["contacts"]
      assert (await mcp.action(call("contacts", {"contact": contact_id}), error=True))[
        "kind"
      ] == "permission_denied"

      facts = []
      args = {
        "addresses": [domain_variant, organizer],
        "collection": calendar_id,
        "limit": 1,
      }
      for _ in range(100):
        page = await mcp.query(call("invitations", args))
        assert len(page["invitations"]) <= 1 and page["scanned"] <= 50
        assert not page["omitted"]
        facts.extend(page["invitations"])
        if page["complete"]:
          break
        assert page["next"] is not None
        args["after"] = page["next"]
      else:
        pytest.fail("invitation pagination did not finish")
      assert len(facts) == 3
      assert {fact["block"] for fact in facts} == {event_id}
      assert {fact["uid"] for fact in facts} == {event_uid}
      assert {
        (f["role"], f["address"], f["partstat"], f["recurrence_id"], f["dtstart"])
        for f in facts
      } == {
        ("organizer", organizer, None, None, "20261021T090000"),
        ("attendee", email, "ACCEPTED", None, "20261021T090000"),
        ("attendee", email, "DECLINED", "20261022T090000", "20261022T110000"),
      }
      assert all(fact["dtstart_params"] == {"TZID": ["Asia/Shanghai"]} for fact in facts)
      exception = next(f for f in facts if f["recurrence_id"])
      assert exception["recurrence_id_params"] == {"TZID": ["Asia/Shanghai"]}
      assert all("attendance" not in json.dumps(fact) for fact in facts)
      assert not requested_ids.intersection(
        photo_ids | {removed_contact_id, removed_event_id}
      )
      args = {"addresses": [email.upper()], "collection": calendar_id}
      for _ in range(100):
        page = await mcp.query(call("invitations", args))
        assert page["invitations"] == []
        if page["complete"]:
          break
        assert page["next"] is not None
        args["after"] = page["next"]
      else:
        pytest.fail("case-sensitive mailbox pagination did not finish")

  try:
    with monkeypatch.context() as patch:
      patch.setattr(BlockRepository, "get_many", spy)
      async_runner.run(journey(patch))
  finally:
    with dav_client(password) as dav:
      dav.delete(active_card_path)
      dav.delete(calendar_path)
