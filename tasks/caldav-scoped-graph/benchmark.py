"""Compare DAV requests on an exclusively disposable, migrated PostgreSQL database."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import selectors
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import statistics
import sys
from threading import Thread
from time import perf_counter


SIZES = (2400, 1100, 800, 600, 100)
PASSWORD = "caldav-benchmark-local-only-password"
COLLECTION = "/caldav/inkcre/scoped-0/"
RESOURCE = COLLECTION + "0.ics"
PROP = '<D:propfind xmlns:D="DAV:"><D:prop><D:displayname/><D:resourcetype/></D:prop></D:propfind>'
MULTIGET = (
  '<C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
  f"<D:prop><D:getetag/><C:calendar-data/></D:prop><D:href>{RESOURCE}</D:href>"
  "<D:href>/caldav/inkcre/scoped-0/100.ics</D:href></C:calendar-multiget>"
)
QUERY = (
  '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
  '<D:prop><D:getetag/></D:prop><C:filter><C:comp-filter name="VCALENDAR">'
  '<C:comp-filter name="VEVENT"/></C:comp-filter></C:filter>'
  "</C:calendar-query>"
)
SYNC = (
  '<D:sync-collection xmlns:D="DAV:"><D:sync-token/>'
  "<D:sync-level>1</D:sync-level><D:prop><D:getetag/></D:prop></D:sync-collection>"
)


class PostgresRelay(BaseRequestHandler):
  def handle(self):
    pending = bytearray()
    with (
      socket.create_connection(self.server.upstream) as upstream,
      selectors.DefaultSelector() as selector,
    ):
      for source, destination in ((self.request, upstream), (upstream, self.request)):
        selector.register(source, selectors.EVENT_READ, destination)
      while True:
        for key, _mask in selector.select():
          chunk = key.fileobj.recv(65536)
          if not chunk:
            return
          if key.fileobj is upstream:
            self.server.response_bytes += len(chunk)
            pending.extend(chunk)
            offset = 0
            while offset + 5 <= len(pending):
              size = int.from_bytes(pending[offset + 1 : offset + 5], "big") + 1
              if size < 5:
                raise ValueError("Expected unencrypted PostgreSQL response frames")
              if offset + size > len(pending):
                break
              self.server.rows += pending[offset] == ord("D")  # PostgreSQL DataRow
              offset += size
            del pending[:offset]
          key.data.sendall(chunk)


class Meter(ThreadingTCPServer):
  daemon_threads = True

  def __init__(self, upstream):
    super().__init__(("127.0.0.1", 0), PostgresRelay)
    self.upstream = upstream
    self.response_bytes = 0
    self.rows = 0

  def read(self):
    return self.response_bytes, self.rows


def vcalendar(uid):
  return "\r\n".join(
    (
      "BEGIN:VCALENDAR",
      "VERSION:2.0",
      "PRODID:-//InKCre//Scoped benchmark//EN",
      "BEGIN:VEVENT",
      f"UID:{uid}",
      "DTSTAMP:20261020T000000Z",
      "DTSTART:20261020T010000Z",
      "DTEND:20261020T020000Z",
      f"SUMMARY:{uid}",
      "END:VEVENT",
      "END:VCALENDAR",
      "",
    )
  )


def seed():
  from sqlalchemy import insert, select
  from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
  from inkcre_core.schemas.info_base.relation import RelationModel
  from extensions.caldav.codec import extract
  from extensions.caldav.schema import CALENDAR, COLLECTION as RESOLVER, MEMBER
  from extensions.caldav.schema import CollectionContent, GraphContent
  from tests.database import TestSession, seed_blocks

  with TestSession() as session, session.begin():
    assert not session.scalars(
      select(BlockModel.id).where(BlockModel.resolver == RESOLVER)
    ).first(), "Seed requires a fresh disposable database"
    collections = seed_blocks(
      [
        BlockForm(
          resolver=RESOLVER,
          content=CollectionContent(path="inkcre", props={}).model_dump_json(),
        ),
        *[
          BlockForm(
            resolver=RESOLVER,
            content=CollectionContent(
              path=f"inkcre/scoped-{index}",
              props={"tag": "VCALENDAR", "D:displayname": f"Benchmark {index}"},
            ).model_dump_json(),
          )
          for index in range(len(SIZES))
        ],
      ],
      session,
    )
    description = "\r\n".join(
      ["DESCRIPTION:" + ("abcdefghij" * 6)] + [" " + ("abcdefghij" * 7)] * 41
    )
    for index, count in enumerate(SIZES):
      forms = []
      links = []
      for number in range(count):
        text = vcalendar(f"{index}-{number}").replace(
          "END:VEVENT", description + "\r\nEND:VEVENT"
        )
        remainder, (prop,) = extract(text)
        links.append(prop.link.to_relation())
        forms.extend(
          [
            BlockForm(
              resolver=CALENDAR,
              content=GraphContent(
                href=f"{number}.ics", remainder=remainder
              ).model_dump_json(),
            ),
            BlockForm(resolver="core.text.v1", content=prop.value),
          ]
        )
      blocks = seed_blocks(forms, session)
      relations = []
      for resource, value, link in zip(blocks[::2], blocks[1::2], links, strict=True):
        relations.extend(
          [
            {
              "from_block_id": collections[index + 1].id,
              "to_block_id": resource.id,
              "content": MEMBER,
            },
            {"from_block_id": resource.id, "to_block_id": value.id, "content": link},
          ]
        )
      session.execute(insert(RelationModel), relations)


def measure(meter, selected_cases):
  from app.core import CORE
  from app.engine import ASYNC_DB_ENGINE
  from extensions.caldav import Extension
  from tests.extensions.runtime_support import publish_extension

  with CORE.bind():
    published = publish_extension(Extension, {"password": PASSWORD}, persist_config=True)
  with published.client as dav:
    dav.auth = ("inkcre", PASSWORD)
    # Reuse connections after a warmup request and measure the real auth / DAV adapter.
    assert (
      dav.request("PROPFIND", COLLECTION, content=PROP, headers={"Depth": "0"}).status_code
      == 207
    )
    original = dav.get(RESOURCE)
    assert original.status_code == 200
    cases = {
      "collection-props": ("PROPFIND", COLLECTION, PROP, {"Depth": "0"}, 207),
      "resource-get": ("GET", RESOURCE, "", {}, 200),
      "calendar-multiget": ("REPORT", COLLECTION, MULTIGET, {}, 207),
      "calendar-query": ("REPORT", COLLECTION, QUERY, {}, 207),
      "initial-sync": ("REPORT", COLLECTION, SYNC, {}, 207),
      "conditional-put-rejected": (
        "PUT",
        RESOURCE,
        original.text,
        {"If-Match": '"stale"'},
        412,
      ),
      "conditional-put-accepted": (
        "PUT",
        RESOURCE,
        original.text,
        {"If-Match": original.headers["etag"]},
        204,
      ),
    }
    assert set(selected_cases) <= cases.keys(), "Unknown DAV case"
    for name, (method, path, content, headers, status) in cases.items():
      if selected_cases and name not in selected_cases:
        continue
      samples = []
      for _ in range(3):
        before = meter.read()
        start = perf_counter()
        response = dav.request(method, path, content=content.encode(), headers=headers)
        elapsed_ms = (perf_counter() - start) * 1000
        assert response.status_code == status, response.text
        pg_bytes, rows = (
          end - begin for begin, end in zip(before, meter.read(), strict=True)
        )
        samples.append((elapsed_ms, pg_bytes, rows))
      print(
        json.dumps(
          {
            "case": name,
            "status": status,
            "http_bytes": len(response.content),
            "body_sha256": sha256(response.content).hexdigest(),
            "etag": response.headers.get("etag"),
            "median_ms": round(statistics.median(t for t, _, _ in samples), 1),
            "median_pg_bytes": statistics.median(b for _, b, _ in samples),
            "median_rows": statistics.median(r for _, _, r in samples),
          },
          ensure_ascii=False,
        ),
        flush=True,
      )
    dav.portal.call(ASYNC_DB_ENGINE.dispose)
  with CORE.bind():
    published.unpublish()


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--source", type=Path, default=Path.cwd(), help="checkout to import")
  parser.add_argument(
    "--seed", action="store_true", help="insert fixture into a fresh database"
  )
  parser.add_argument("--case", action="append", default=[], help="measure only this case")
  args = parser.parse_args()
  sys.path.insert(0, str(args.source.resolve()))
  from sqlalchemy.engine import make_url

  url = make_url(os.environ["INKCRE_TEST_DATABASE_URL"])
  assert url.host in ("127.0.0.1", "localhost") and url.port, "Use loopback PostgreSQL"
  with Meter((url.host, url.port)) as meter:
    thread = Thread(target=meter.serve_forever, daemon=True)
    thread.start()
    try:
      url = url.set(host="127.0.0.1", port=meter.server_address[1]).update_query_dict(
        {"sslmode": "disable", "gssencmode": "disable"}
      )
      os.environ.update(
        {
          "INKCRE_TEST_DATABASE_URL": url.render_as_string(hide_password=False),
          "DATABASE_URL": url.render_as_string(hide_password=False),
        }
      )
      if args.seed:
        seed()
      else:
        measure(meter, args.case)
    finally:
      meter.shutdown()
      thread.join()


if __name__ == "__main__":
  main()
