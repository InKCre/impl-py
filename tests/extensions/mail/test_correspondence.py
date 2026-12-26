"""Read authorized Mail correspondence through a real MCP Sink and PostgreSQL."""

from datetime import datetime
import json
from uuid import uuid4

import pytest

from extensions.mail.reconcile import EMAIL_ADDRESS_RESOLVER, EMAIL_RESOLVER
from extensions.mail.schema import (
  CanonicalEmail,
  CanonicalEmailAddress,
  ParticipantRelation,
)
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.relation import RelationModel
from tests.extension_program.harness import QUERY, serve_extension


@pytest.mark.database
def test_mail_correspondence_program(async_runner, monkeypatch):
  async def journey():
    local = f"Alice-{uuid4().hex}"
    address = f"{local}@xn--bcher-kva.example"
    other = f"Bob-{uuid4().hex}@example.org"
    created: list[int] = []

    async with graph_uow() as graph:

      async def block(resolver: str, content: str) -> int:
        row = await graph.blocks.create(BlockForm(resolver=resolver, content=content))
        assert row.id is not None
        created.append(row.id)
        return row.id

      async def address_block(value: str) -> int:
        return await block(
          EMAIL_ADDRESS_RESOLVER, CanonicalEmailAddress(address=value).model_dump_json()
        )

      async def email(
        subject: str, authored: str | None, resolver: str = EMAIL_RESOLVER
      ) -> int:
        return await block(
          resolver,
          CanonicalEmail(
            subject=subject,
            message_id=f"{uuid4()}@example.org",
            authored_at=datetime.fromisoformat(authored) if authored else None,
          ).model_dump_json(),
        )

      async def participant(source: int, target: int, role, order: int = 0) -> int:
        relation = await graph.relations.fetchsert(
          RelationModel(
            from_=source,
            to_=target,
            content=ParticipantRelation(
              role=role, order=order, display_name="Original name"
            ).model_dump_json(),
          )
        )
        assert relation.id is not None
        return relation.id

      async def raw(source: int, target: int, content: str):
        await graph.relations.fetchsert(
          RelationModel(from_=source, to_=target, content=content)
        )

      alice, duplicate, bob = [
        await address_block(value) for value in (address, address, other)
      ]
      lower_case = await address_block(address.lower())
      malformed_address = await block(
        EMAIL_ADDRESS_RESOLVER, json.dumps({"address": address, "extra": True})
      )
      wrong_address = await block(
        "core.text.v1", CanonicalEmailAddress(address=address).model_dump_json()
      )

      first = await email("Multiple matching participants", "2026-01-31T23:45:00+00:00")
      from_id = await participant(first, alice, "from")
      cc_id = await participant(first, duplicate, "cc", 1)
      to_id = await participant(first, bob, "to")
      await participant(first, alice, "bcc")
      second = await email(
        "UTC January despite authored offset", "2026-02-01T01:30:00+02:00"
      )
      await participant(second, alice, "to")
      excluded = await email("Reply-To and blind copy only", "2026-01-31T12:00:00+00:00")
      await participant(excluded, alice, "reply_to")
      await participant(excluded, bob, "bcc")
      undated = await email("No Date header", None)
      await participant(undated, alice, "from")
      outside = await email("Exclusive upper date", "2026-02-01T00:00:00+00:00")
      await participant(outside, alice, "from")
      naive = await email("Date with unknown offset", "2026-01-01T00:00:00")
      await participant(naive, alice, "from")
      malformed = await email("Malformed relationships", "2026-01-31T12:00:00+00:00")
      await raw(malformed, alice, '{"role":"from"}')
      await raw(malformed, alice, '{"role":"from","order":"0"}')
      await raw(malformed, alice, '{"role":"from","order":0,"extra":true}')
      await raw(malformed, alice, "from")
      case_only = await email("Different local part", "2026-01-31T12:00:00+00:00")
      await participant(case_only, lower_case, "from")
      wrong_targets = await email(
        "Wrong address content or resolver", "2026-01-31T12:00:00+00:00"
      )
      await participant(wrong_targets, malformed_address, "from")
      await participant(wrong_targets, wrong_address, "cc")
      reversed_edge = await email("Reverse direction", "2026-01-31T12:00:00+00:00")
      await participant(alice, reversed_edge, "from")
      wrong_source = await email(
        "Different resolver", "2026-01-31T12:00:00+00:00", resolver="core.text.v1"
      )
      await participant(wrong_source, alice, "from")
      malformed_email = await block(EMAIL_RESOLVER, "invalid JSON")
      await participant(malformed_email, alice, "from")

    try:
      async with serve_extension(monkeypatch, "inkcre/mail") as mcp:
        assert QUERY not in await mcp.tools()
        assert (await mcp.query("help()", error=True))["kind"] == "permission_denied"
        mcp.grant(write=False)
        assert (await mcp.tools())[QUERY].annotations.read_only_hint is True
        guide = await mcp.query('help("mail")')
        assert "def mail_addresses(" in guide and "def mail_correspondence(" in guide

        missing = 2**31 - 1
        lookup = {"blocks": [bob, alice, alice, wrong_address, malformed_address, missing]}
        assert await mcp.query(f"mail_addresses({lookup!r})") == {
          "addresses": [
            {"block": bob, "address": other},
            {"block": alice, "address": address},
          ],
          "missing": [wrong_address, malformed_address, missing],
        }

        query = {
          "addresses": [f" {local}@BÜCHER.Example ", other],
          "since": "2026-01-01",
          "before": "2026-02-01",
          "limit": 1,
        }
        page_ids = []
        matches = {}
        saw_filtered_page = False
        for _ in range(12):
          page = await mcp.query(f"mail_correspondence({query!r})")
          assert len(page["emails"]) <= 1
          for result in page["emails"]:
            page_ids.append(result["block"])
            matches[result["block"]] = result
          cursor = page["next_cursor"]
          if cursor is None:
            break
          if not page["emails"]:
            saw_filtered_page = True
          query["cursor"] = cursor
        else:
          pytest.fail("Correspondence pagination did not terminate")

        assert saw_filtered_page
        assert page_ids == [naive, second, first]
        assert matches[second]["authored_at"] == "2026-02-01T01:30:00+02:00"
        assert matches[first]["subject"] == "Multiple matching participants"
        assert matches[first]["message_id"] is not None
        assert matches[first]["participants"] == [
          {
            "role": "from",
            "order": 0,
            "display_name": "Original name",
            "relation": from_id,
            "address_block": alice,
            "address": address,
          },
          {
            "role": "cc",
            "order": 1,
            "display_name": "Original name",
            "relation": cc_id,
            "address_block": duplicate,
            "address": address,
          },
          {
            "role": "to",
            "order": 0,
            "display_name": "Original name",
            "relation": to_id,
            "address_block": bob,
            "address": other,
          },
        ]
        all_dates = {"addresses": [address]}
        without_date = await mcp.query(f"mail_correspondence({all_dates!r})")
        assert {result["block"] for result in without_date["emails"]} == {
          first,
          second,
          naive,
          outside,
          undated,
        }
        additional = {"addresses": [address, other], "roles": ["reply_to", "bcc"]}
        additional_roles = await mcp.query(f"mail_correspondence({additional!r})")
        assert {result["block"] for result in additional_roles["emails"]} == {
          first,
          excluded,
        }

        for bad in (
          {"addresses": []},
          {"addresses": ["invalid"]},
          {"addresses": [address], "limit": 101},
          {"addresses": [address], "since": "2026-01-01", "before": "2026-01-01"},
        ):
          assert (await mcp.query(f"mail_correspondence({bad!r})", error=True))[
            "kind"
          ] == "function_error"
    finally:
      async with graph_uow() as graph:
        for block_id in created:
          await graph.blocks.delete(block_id)

  async_runner.run(journey())
