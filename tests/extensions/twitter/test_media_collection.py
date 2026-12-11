from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from extensions.twitter import media_collection
from extensions.twitter.media_storage import MaterializeMediaResult
from extensions.twitter.model import TwitterMedia
from inkcre_core.schemas.job import JobModel
from inkcre_core.persistence.job.uow import JobUnitOfWork


@pytest.mark.anyio
async def test_automatic_collection_admits_only_supported_media(monkeypatch):
  host = SimpleNamespace(
    running={"inkcre/twitter"},
    get=AsyncMock(return_value=SimpleNamespace(config={})),
  )
  create = AsyncMock()
  monkeypatch.setattr(media_collection, "EXTENSION_HOST", host)
  monkeypatch.setattr(media_collection.JobManager, "create_in_uow", create)
  media = [
    TwitterMedia(id="1", type="photo", url="https://pbs.twimg.com/media/one?format=png"),
    TwitterMedia(id="2", type="photo", url="https://example.org/media/two"),
  ]
  uow = cast(JobUnitOfWork, object())
  await media_collection.enqueue_media_collection(media, {"1": 11, "2": 12}, uow)
  create.assert_not_called()

  host.get.return_value.config = {"media_storage_id": 4}
  await media_collection.enqueue_media_collection(media, {"1": 11, "2": 12}, uow)
  create.assert_awaited_once_with(
    media_collection.MediaCollection.type,
    {"media_block_ids": [11], "target_storage_id": 4},
    uow=uow,
  )


@pytest.mark.anyio
async def test_collection_retains_success_and_records_later_failure(monkeypatch):
  save = AsyncMock(
    side_effect=[
      HTTPException(502),
      MaterializeMediaResult(content_block_id=21, storage_id=3, status="created"),
    ]
  )
  monkeypatch.setattr(media_collection, "save_captured_media", save)
  job = JobModel(type=media_collection.MediaCollection.type)
  parameters = media_collection.MediaCollectionParameters(
    media_block_ids=[11, 12], target_storage_id=4
  )
  with pytest.raises(ValueError, match="1 captured X media"):
    await media_collection.MediaCollection.handle(job, parameters)
  assert save.await_count == 2
  assert job.state == {"saved": 1, "existing": 0, "failures": {"11": "502"}}
