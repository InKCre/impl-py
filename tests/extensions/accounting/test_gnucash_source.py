"""Historical GnuCash receipts can reference a Core file or a legacy blob."""

import pytest

from extensions.accounting.graph import Graph, row_id
from inkcre_core.business.info_base.files import store_file
from inkcre_core.persistence.info_base.uow import graph_uow


@pytest.mark.database
async def test_gnucash_source_compatibility(accounting_api):
  raw = b"<gnc-v2/>"
  receipts = []
  async with graph_uow() as uow:
    graph = Graph(uow)
    for source in (
      await store_file(uow, raw, "gnucash.xml", "application/xml"),
      await graph.add("source_file", {"blob_id": str(await uow.storage.create_blob(raw))}),
    ):
      request = await graph.add("import", {"result": {"book_id": 7}})
      await graph.links([(row_id(request), row_id(source), "source_file")])
      receipts.append(row_id(request))
    discarded = row_id(await graph.add("import", {"preview": {"can_commit": True}}))

  for identity in receipts:
    url = f"/imports/gnucash/{identity}"
    receipt = (await accounting_api.get(url)).raise_for_status().json()
    assert receipt["status"] == "finished" and receipt["book_id"] == 7
    assert (await accounting_api.get(url + "/source")).content == raw

  url = f"/imports/gnucash/{discarded}"
  assert (await accounting_api.get(url)).json()["phase"] == "preview"
  assert (await accounting_api.get(url + "/source")).status_code == 404
