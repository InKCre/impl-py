"""The Peer returns a stored Block. Only a reader interprets the stored bytes."""

from contextlib import nullcontext

import fastapi
import httpx
import pytest

from extensions.mail import Extension
from extensions.mail.reconcile import MIME_PART_RESOLVER
from extensions.mail.resolver import MailMimePartResolver
from inkcre_core.business.info_base.resolver import (
  ResolverContentError,
  register_core_resolvers,
)
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm


@pytest.mark.database
def test_materialization_during_drain_serves_only_saved_blocks(
  async_runner, application_core_scope, monkeypatch, sql_reads
):
  async def scenario():
    register_core_resolvers()
    await StorageManager.setup_builtin_storages_async()
    storage = await StorageManager.get_storage_async(-4)
    assert isinstance(storage, WritableStorage)
    async with graph_uow() as graph:
      root = await graph.blocks.create(
        BlockForm(resolver=MIME_PART_RESOLVER, content='{"media_type":"image/png"}')
      )
      pointer = await storage.create_content(b"not a PNG", graph.storage)
      child = await graph.blocks.create(
        BlockForm(resolver="core.image.v1", storage=-4, content=pointer)
      )
      assert root.id and child.id

    monkeypatch.setattr(application_core_scope, "admit", lambda owner: nullcontext(False))
    router = fastapi.APIRouter(prefix="/mail")
    Extension._register_apis(router)
    app = fastapi.FastAPI()
    app.include_router(router)
    url = "/mail/mime-parts/materialize"
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
      assert (await client.post(url, json={"block": -1})).status_code == 404
      assert (await client.post(url, json={"block": child.id})).status_code == 422
      assert (await client.post(url, json={"block": root.id})).status_code == 409
      async with graph_uow() as graph:
        await graph.relations.create(root.id, child.id, "content")
      sql_reads.clear()
      response = await client.post(url, json={"block": root.id})
      assert response.status_code == 200
      assert response.json()["id"] == child.id
      assert not any("storage_blobs" in sql for sql in sql_reads)

    with pytest.raises(ResolverContentError, match="invalid image"):
      await MailMimePartResolver(root).get_solved_content(materialize_missing=False)
    assert any("storage_blobs" in sql for sql in sql_reads)

  async_runner.run(scenario())
