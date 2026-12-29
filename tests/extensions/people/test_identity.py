from uuid import uuid4

import pytest

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from tests.extension_program.harness import serve_extension
from extensions.people import identity

pytestmark = pytest.mark.database


def test_decisions_through_authorized_sink(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, "inkcre/people") as mcp:
      async with graph_uow() as graph:
        card, address, note = await graph.blocks.create_many(
          (
            BlockForm(resolver="extensions.caldav.contact.v2", content="{}"),
            BlockForm(
              resolver="extensions.mail.email_address.v1",
              content='{"address":"lin@example.org"}',
            ),
            BlockForm(resolver="core.text.v1", content="林明"),
          )
        )
        assert card.id and address.id and note.id
        unrelated = await graph.relations.create(note.id, address.id, "mentions")

        assert unrelated.id

      def new():
        return f'people_create({{"name": "林明", "key": "{uuid4()}"}})'

      create = new()
      mcp.grant(write=False)
      assert "people_create" not in await mcp.query('help("people")')
      assert (await mcp.action(create, error=True))["kind"] == "permission_denied"
      mcp.grant(write=True)
      person = await mcp.action(create)
      assert await mcp.action(create) == person
      other = await mcp.action(new())
      assert other != person
      by_name = await mcp.query('people_find({"name":"林明"})')
      assert {person, other} <= set(by_name["people"])
      await mcp.action(create.replace("林明", "另一人"), error=True)
      read = f'people_get({{"person": {person}}})'

      def confirm(target, who=person, **kwargs):
        args = dict(person=who, identity=target, basis="名片核对", **kwargs)
        return f"people_confirm({args!r})"

      link = await mcp.action(confirm(address.id, until="2026-04-01"))
      assert await mcp.action(confirm(address.id, until="2026-04-01")) == link
      await mcp.action(confirm(address.id, since="2026-03-31"), error=True)
      await mcp.action(confirm(address.id, since="2026-04-01"))
      await mcp.action(confirm(card.id))
      await mcp.action(confirm(note.id), error=True)
      await mcp.action(
        confirm(address.id, since="2026-04-01", until="2026-04-01"), error=True
      )
      await mcp.action(confirm(address.id, who=other))
      profile = await mcp.query(read)
      as_of = await mcp.query(f'people_get({{"person":{person},"on":"2026-04-01"}})')
      assert len(as_of["bindings"]) == 2
      assert as_of["bindings"][0]["since"] == "2026-04-01"
      assert profile["name"] == "林明"
      assert [binding["kind"] for binding in profile["bindings"]] == [
        "uses",
        "uses",
        "describes",
      ]
      assert profile["bindings"][0]["until"] == "2026-04-01"
      assert profile["bindings"][2]["identity"] == card.id
      async with graph_uow() as graph:
        block = await graph.blocks.get(person)
        assert block is not None and block.resolver == identity.PERSON
        assert await ResolverManager.get(block).get_text(context="lexical") == "林明"
        assert [row.to_ for row in await graph.relations.get_outgoing_many((card.id,))] == [
          person
        ]

      def revoke(who, relation):
        return f'people_revoke({{"person":{who},"relation":{relation}}})'

      await mcp.action(revoke(other, link), error=True)
      await mcp.action(revoke(person, unrelated.id), error=True)
      assert await mcp.action(revoke(person, link)) is True
      assert await mcp.action(revoke(person, link)) is False
      assert len((await mcp.query(read))["bindings"]) == 2
      async with graph_uow() as graph:
        assert await graph.blocks.get(address.id)
        assert await graph.relations.get_many((unrelated.id,))

  async_runner.run(journey())
