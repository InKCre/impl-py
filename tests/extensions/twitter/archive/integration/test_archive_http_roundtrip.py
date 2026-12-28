"""The published x-monkey HTTP surface round-trips native records in PostgreSQL."""

from __future__ import annotations

import json

import pytest
import sqlmodel

from extensions.twitter.archive_session import SESSION_COOKIE_NAME, _issue_session_token
from extensions.twitter.reconcile import POST_RESOLVER, USER_RESOLVER
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from tests.database import TestSession, read_block, read_relations, seed_blocks

pytestmark = pytest.mark.database


async def test_real_http_submit_query_preserves_native_wire_payload(client, full_archive):
  simple_post_id, shared_author_id = str(10**30), str(10**30 + 1)
  (author,) = seed_blocks(
    [BlockForm(resolver=USER_RESOLVER, content=json.dumps({"id": shared_author_id}))]
  )
  assert author.id is not None
  token, _ = _issue_session_token()
  callback = await client.get("/twitter/auth/callback")
  assert callback.status_code == 400 and "Missing OAuth state" in callback.text
  assert (await client.post("/twitter/x-monkey/session", json={})).status_code == 401
  headers = {"Origin": "https://x.com", "X-Tweet-DB-Client": "x-monkey"}
  query_url = "/twitter/x-monkey/api/v1/archive/query"
  missing_cookie = await client.post(
    query_url, json={"posts": [simple_post_id]}, headers=headers
  )
  assert missing_cookie.status_code == 401
  client.cookies.set(SESSION_COOKIE_NAME, token)
  missing_client_header = await client.post(
    query_url, json={"posts": [simple_post_id]}, headers={"Origin": "https://x.com"}
  )
  assert missing_client_header.status_code == 400
  session = await client.get("/twitter/x-monkey/api/v1/session")
  assert session.status_code == 200
  assert session.json()["authenticated"] is True
  assert session.json()["account_url"] == "https://core.example/twitter/x-monkey/account"
  assert (await client.get("/twitter/setup")).status_code == 401

  async def submit(body):
    response = await client.post(
      "/twitter/x-monkey/api/v1/archive/submit", json=body, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()

  async def query(body):
    response = await client.post(query_url, json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()

  assert (await submit({"posts": []}))["summary"]["total"] == 0
  simple_post = {
    "id": simple_post_id,
    "authorId": shared_author_id,
    "createdAt": "2026-10-19T12:00:00Z",
    "text": {"text": "HTTP to PostgreSQL round trip"},
  }
  assert (await submit({"posts": [simple_post]}))["posts"][0]["status"] == "accepted"
  with TestSession() as db:
    simple_root = db.exec(
      sqlmodel.select(BlockModel).where(BlockModel.resolver == POST_RESOLVER)
    ).one()
  assert simple_root.id is not None
  assert any(
    edge.to_block_id == author.id
    for edge in read_relations(simple_root.id, include_in=False)
  )
  assert (await query({"posts": [simple_post_id]}))["posts"] == [
    {"id": simple_post_id, "status": "found", "data": simple_post}
  ]

  submitted = await submit(full_archive)
  assert submitted["summary"]["total"] == sum(map(len, full_archive.values()))
  assert submitted["users"][0]["status"] == "unchanged"
  missing = await query({"users": [full_archive["users"][0]["id"]]})
  assert missing["users"][0]["status"] == "missing"
  profile = await submit({"users": full_archive["users"]})
  assert profile["users"][0]["status"] == "accepted"
  response = await query(
    {kind: [record["id"] for record in records] for kind, records in full_archive.items()}
  )
  for kind, records in full_archive.items():
    assert [item["status"] for item in response[kind]] == ["found"] * len(records)
    assert [item["data"] for item in response[kind]] == records
  preserved = read_block(author.id)
  assert preserved is not None and preserved.content == author.content
