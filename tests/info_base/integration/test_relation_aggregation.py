from dataclasses import replace
from fractions import Fraction
import json

import pytest

from inkcre_core.business.info_base.services import RelationService
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.aggregation import (
  AggregateEdge,
  AggregateField,
  AggregateFilter,
  RelationAggregate,
  RelationAggregateQuery,
)
from inkcre_core.schemas.info_base.block import BlockForm


@pytest.mark.database
def test_relation_aggregation_over_bound_endpoints(async_runner):
  async def scenario():
    owned: list[int] = []

    async def block(uow: GraphUnitOfWork, resolver: str, content: str) -> int:
      row = await uow.blocks.create(BlockForm(resolver=resolver, content=content))
      assert row.id is not None
      owned.append(row.id)
      return row.id

    try:
      async with graph_uow() as uow:
        group = await block(uow, "test.collection", "{}")
        label = await block(uow, "test.label", '{"kind":"selected"}')
        await uow.relations.create(group, label, "category")
        for tag, amount in [
          ("first", "1/3"),
          ("first", "2/3"),
          ("first", "-1/7"),
          ("first", "0.20"),
          ("second", "-9007199254740993.000000000000000001"),
          (None, "1/11"),
        ]:
          item = await block(uow, "test.item", json.dumps({"tag": tag, "weight": amount}))
          await uow.relations.create(group, item, "contains")
        unrelated = await block(uow, "test.item", "not JSON")
        await uow.relations.create(group, unrelated, "mentions")

        query = RelationAggregateQuery(
          edges=(
            AggregateEdge("group", "contains", "in"),
            AggregateEdge("label", "category", "out", source="group"),
          ),
          resolvers=(("root", "test.item"),),
          filters=(
            AggregateFilter(AggregateField("group"), "eq", group),
            AggregateFilter(AggregateField("label", "kind"), "eq", "selected"),
          ),
          group_by=(AggregateField("group"), AggregateField(key="tag")),
          sum_field=AggregateField(key="weight"),
        )
        assert set(await uow.relations.aggregate(query)) == {
          RelationAggregate((group, "first"), 4, Fraction(37, 35)),
          RelationAggregate(
            (group, "second"), 1, Fraction("-9007199254740993.000000000000000001")
          ),
          RelationAggregate((group, None), 1, Fraction(1, 11)),
        }

      counted = await RelationService.aggregate(replace(query, group_by=(), sum_field=None))
      assert counted == (RelationAggregate((), 6, None),)
      assert (
        await RelationService.aggregate(
          replace(
            query,
            filters=(
              *query.filters,
              AggregateFilter(AggregateField(key="tag"), "eq", "absent"),
            ),
          )
        )
        == ()
      )

      for content in ('{"weight":"1/0"}', "not JSON"):
        async with graph_uow() as uow:
          malformed = await block(uow, "test.item", content)
          await uow.relations.create(group, malformed, "contains")
        with pytest.raises(ValueError, match="exact number"):
          await RelationService.aggregate(query)
        async with graph_uow() as uow:
          await uow.blocks.delete(malformed)
        owned.remove(malformed)
    finally:
      async with graph_uow() as uow:
        for identity in reversed(owned):
          await uow.blocks.delete(identity)

  async_runner.run(scenario())
