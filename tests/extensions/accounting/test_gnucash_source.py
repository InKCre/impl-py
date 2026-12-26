"""New GnuCash originals use Core file storage and older receipts remain readable."""

import pytest

from extensions.accounting import gnucash
from extensions.accounting.graph import Graph, row_id
from inkcre_core.business.info_base.files import FILE_RESOLVER
from inkcre_core.persistence.info_base.uow import graph_uow


@pytest.mark.database
def test_gnucash_source_compatibility(async_runner):
  async def exercise():
    raw = b"<?xml version='1.0'?>\n<gnc-v2/>"
    async with graph_uow() as uow:
      graph = Graph(uow)
      request = await gnucash.stage_source(graph, raw, gnucash.ImportOptions())
      source = await gnucash.source_block(graph, request)
      assert source.resolver == FILE_RESOLVER
      assert source.file_metadata is not None
      assert source.file_metadata.filename == "gnucash.xml"
      assert await gnucash.source_bytes(graph, source) == raw

      legacy = await graph.add(
        "source_file", {"blob_id": str(await uow.storage.create_blob(raw))}
      )
      old_request = await graph.add("import", {})
      await graph.links([(row_id(old_request), row_id(legacy), "source_file")])
      old_source = await gnucash.source_block(graph, row_id(old_request))
      assert await gnucash.source_bytes(graph, old_source) == raw

  async_runner.run(exercise())
