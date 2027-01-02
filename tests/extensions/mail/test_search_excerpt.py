import asyncio
import json
from types import SimpleNamespace
from typing import cast

from app.persistence.source.uow import SourceUnitOfWork

from app.schemas.info_base.block import BlockModel
from inkcre_core.business.source import SourceSearchHit, SourceSearchPage

from extensions.mail import reconcile


def test_collected_search_excerpt_prefers_matching_body_context():
  excerpt = reconcile._format_collected_excerpt(
    ["Older billing date 2025-12-01.", "Statement starts 2026-01-01 and ends 2026-01-31."],
    ["statement.zip [part 42]"],
    "Sender <billing@example.test>",
    "2026-01-01",
  )

  assert excerpt is not None
  assert "2026-01-01 and ends 2026-01-31" in excerpt
  assert "statement.zip [part 42]" in excerpt
  assert "Sender <billing@example.test>" not in excerpt


def test_collected_search_excerpt_uses_body_start_without_body_match():
  excerpt = reconcile._format_collected_excerpt(
    ["A different archived message."],
    [],
    "Sender <billing@example.test>",
    "missing phrase",
  )

  assert excerpt == "A different archived message."


def test_collected_search_excerpt_stays_within_source_hit_limit():
  excerpt = reconcile._format_collected_excerpt(
    ["match " + "x" * 900],
    [f"file-{index}.pdf [part {index}]" for index in range(20)],
    None,
    "match",
  )

  assert excerpt is not None
  assert len(excerpt) == 512


def test_association_batches_direct_components_and_isolates_old_child_errors(monkeypatch):
  email_blocks = {
    100: BlockModel(id=100, resolver=reconcile.EMAIL_RESOLVER, content="{}"),
    101: BlockModel(id=101, resolver=reconcile.EMAIL_RESOLVER, content="{}"),
  }
  component_blocks = {
    200: BlockModel(id=200, resolver="core.text.v1", content="body-200"),
    201: BlockModel(
      id=201,
      resolver=reconcile.MIME_PART_RESOLVER,
      content=json.dumps({"media_type": "application/zip", "filename": "archive.zip"}),
    ),
    202: BlockModel(id=202, resolver="core.text.v1", content="stale-body"),
  }
  outgoing = (
    SimpleNamespace(from_=100, to_=200, content='{"role":"body","part_id":"1"}'),
    SimpleNamespace(from_=100, to_=201, content='{"role":"attachment","part_id":"2"}'),
    SimpleNamespace(from_=101, to_=202, content='{"role":"body","part_id":"1"}'),
  )

  class Relations:
    async def get_outgoing_blocks(self, *_args, **_kwargs):
      return ((None, BlockModel(id=10, resolver=reconcile.MAILBOX_RESOLVER, content="{}")),)

    async def find_json_field_many(self, *_args, **_kwargs):
      return (
        SimpleNamespace(
          from_=10, to_=100, content='{"type":"contains","uid_validity":7,"uid":1}'
        ),
        SimpleNamespace(
          from_=10, to_=101, content='{"type":"contains","uid_validity":7,"uid":2}'
        ),
      )

    async def get_outgoing_many(self, block_ids):
      assert set(block_ids) == {100, 101}
      return outgoing

  class Blocks:
    async def get_many(self, ids):
      if set(ids) == {100, 101}:
        return tuple(email_blocks.values())
      assert set(ids) == {200, 201, 202}
      return tuple(component_blocks.values())

  class Resolver:
    def __init__(self, block):
      self.block = block

    async def get_text(self, *, materialize_missing):
      assert materialize_missing is False
      if self.block.id == 202:
        raise ValueError("stale archived body")
      return "opening line from archived body; no subject phrase here"

  monkeypatch.setattr(reconcile.ResolverManager, "get", Resolver)
  uow = SimpleNamespace(graph=SimpleNamespace(relations=Relations(), blocks=Blocks()))
  page = SourceSearchPage(
    hits=(
      SourceSearchHit(
        locator={"mailbox": "INBOX", "uid_validity": 7, "uid": 1},
        label="Same subject",
        excerpt="sender one",
      ),
      SourceSearchHit(
        locator={"mailbox": "INBOX", "uid_validity": 7, "uid": 2},
        label="Same subject",
        excerpt="sender two",
      ),
    ),
    scope="INBOX",
  )

  enriched = asyncio.run(
    reconcile.associate_collected_hits(
      cast(SourceUnitOfWork, uow), 5, page, query="same subject"
    )
  )

  assert enriched.hits[0].block == 100
  assert enriched.hits[0].excerpt is not None
  assert enriched.hits[0].excerpt.startswith("opening line from archived body")
  assert "archive.zip [part 201]" in enriched.hits[0].excerpt
  assert enriched.hits[1].block == 101
  assert enriched.hits[1].excerpt == "sender two"


def test_archived_snippets_preserve_full_wire_page_and_exclusive_cursor():
  from inkcre_core.business.source.search import SOURCE_SEARCH_INLINE_BYTES

  page = SourceSearchPage(
    hits=tuple(
      SourceSearchHit(locator={"uid": i}, excerpt="sender", block=i)
      for i in range(80, 0, -1)
    ),
    next_cursor="opaque",
    coverage="partial",
  )
  text = '票据"\n' * 160
  richer = reconcile._enrich_page(page, [text] * len(page.hits))
  assert len(richer.model_dump_json().encode()) <= SOURCE_SEARCH_INLINE_BYTES
  assert richer.next_cursor == "opaque" and richer.coverage == "partial"
  assert [hit.block for hit in richer.hits] == list(range(80, 0, -1))
  assert {hit.excerpt for hit in richer.hits} == {text, "sender"}
