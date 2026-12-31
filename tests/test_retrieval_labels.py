import datetime
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from inkcre_core.business import feature_retrieval as feature
from inkcre_core.business.graph_retrieval import semantic
from inkcre_core.business.graph_retrieval.propagation import Edge
from inkcre_core.business.info_base import labels
from inkcre_core.business.retrieval_program.host import RetrievalHost
from inkcre_core.schemas.feature_retrieval import FeatureQuery, FeatureResult
from inkcre_core.schemas.info_base.block import BlockModel, FileMetadata
from inkcre_core.schemas.retrieval import RetrievalItem


async def test_feature_graph_and_program_labels_never_open_storage(monkeypatch):
  version = datetime.datetime.now(datetime.UTC)
  records = {
    i: BlockModel(
      id=i,
      storage=4,
      resolver="core.pdf.v1",
      content=FileMetadata(filename=filename).wrap("private/pointer"),
      updated_at=version,
      created_at=version,
    )
    for i, filename in enumerate(("月报.pdf", None, "", "原始.pdf"), 1)
  }
  open_object = AsyncMock(side_effect=AssertionError("unexpected Storage I/O"))
  monkeypatch.setattr(BlockModel, "get_hydrated_content", open_object)
  current = AsyncMock(return_value={2: "PDF <索引标题>"})

  @asynccontextmanager
  async def projections():
    from types import SimpleNamespace

    yield SimpleNamespace(current_labels=current)

  monkeypatch.setattr(labels, "lexical_read_uow", projections)

  def items():
    return [
      RetrievalItem(
        entity=f"block:{i}", label="已有证据" if i == 4 else None, score=1, reasons=[]
      )
      for i in records
    ]

  async def semantic_page(request, blocks):
    blocks.update(records)
    return FeatureResult.page(items(), None)

  monkeypatch.setattr(feature, "_semantic", semantic_page)
  result = await feature.retrieve_features(
    FeatureQuery(query="月报", features=("semantic",))
  )
  expected = ["月报.pdf", "PDF <索引标题>", "block:3", "已有证据"]
  assert [item.label for item in result.items] == expected
  current.assert_awaited_once_with({2: version, 3: version})
  current.reset_mock()
  host = RetrievalHost()
  host.blocks.update(records)
  for _ in range(2):
    assert [row[1] for row in await host._pack(items())] == expected
  current.assert_awaited_once_with({2: version, 3: version})
  monkeypatch.setattr(semantic, "get_entity_records", AsyncMock(return_value=(records, {})))
  judge = AsyncMock(return_value=["follow"])
  monkeypatch.setattr(semantic, "judge_candidates", judge)
  await semantic._judge_edges(1, "月报", 1, [Edge(5, 2, "附录", "out")])
  assert judge.await_args is not None
  _, question, candidates, _ = judge.await_args.args
  assert expected[0] in question
  assert expected[1] in candidates[0][1]
  open_object.assert_not_awaited()
