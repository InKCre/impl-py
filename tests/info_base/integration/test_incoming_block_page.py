"""Distinct source-block pages across overlapping incoming edges."""

import pytest

from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.relation import RelationModel


@pytest.mark.database
def test_incoming_block_page(async_runner):
  async def journey():
    async with graph_uow() as graph:
      blocks = await graph.blocks.create_many(
        BlockForm(resolver=resolver, content="fixture")
        for resolver in (
          "core.text.v1",
          "core.text.v1",
          "core.text.v1",
          "core.text.v1",
          "core.html.v1",
        )
      )
      first_target, second_target, older, newer, unrelated = (block.id for block in blocks)
      assert first_target and second_target and older and newer and unrelated
      for source, target in (
        (newer, first_target),
        (newer, second_target),
        (older, first_target),
        (unrelated, first_target),
        (first_target, older),
      ):
        await graph.relations.fetchsert(
          RelationModel(from_=source, to_=target, content="edge")
        )
      (first,) = await graph.blocks.get_incoming_block_page(
        (first_target, second_target), resolvers=("core.text.v1",), limit=1
      )
      assert first.id == newer
      (second,) = await graph.blocks.get_incoming_block_page(
        (first_target, second_target), resolvers=("core.text.v1",), limit=1, before=first.id
      )
      assert second.id == older
      assert (
        await graph.blocks.get_incoming_block_page(
          (first_target, second_target),
          resolvers=("core.text.v1",),
          limit=1,
          before=second.id,
        )
        == ()
      )
      for block in blocks:
        assert block.id is not None
        await graph.blocks.delete(block.id)

  async_runner.run(journey())
