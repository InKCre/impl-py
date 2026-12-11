"""Save the supported media from a committed X capture in a separate Job."""

from collections.abc import Sequence

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.business.extension import EXTENSION_HOST
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.schemas.info_base.storage import StorageID
from inkcre_core.schemas.job import JobModel

from . import TwitterExtensionConfig
from .media_storage import _download_url, save_captured_media
from .model import TwitterMedia


EXTENSION_NAME = "inkcre/twitter"


class MediaCollectionParameters(BaseModel):
  model_config = ConfigDict(extra="forbid")

  media_block_ids: list[int] = Field(min_length=1)
  target_storage_id: StorageID


class MediaCollection(
  JobHandler[MediaCollectionParameters],
  job_type="extensions.twitter.collect_media.v1",
  description="Save captured X media to the selected writable Storage",
  parameters_model=MediaCollectionParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: MediaCollectionParameters) -> bool:
    return EXTENSION_NAME in EXTENSION_HOST.running

  @classmethod
  async def handle(cls, job: JobModel, parameters: MediaCollectionParameters) -> None:
    saved = existing = 0
    failures: dict[str, str] = {}
    job.state = {"saved": saved, "existing": existing, "failures": failures}
    for block_id in dict.fromkeys(parameters.media_block_ids):
      try:
        result = await save_captured_media(block_id, parameters.target_storage_id)
      except Exception as error:
        reason = (
          str(error.status_code)
          if isinstance(error, HTTPException)
          else type(error).__name__
        )
        failures[str(block_id)] = reason
      else:
        if result.status == "created":
          saved += 1
        else:
          existing += 1
      job.state = {"saved": saved, "existing": existing, "failures": failures}
    if failures:
      raise ValueError(f"Could not save {len(failures)} captured X media objects")


async def enqueue_media_collection(
  media: Sequence[TwitterMedia], block_ids: dict[str, int], uow: JobUnitOfWork
) -> None:
  if EXTENSION_NAME not in EXTENSION_HOST.running:
    return
  installed = await EXTENSION_HOST.get(EXTENSION_NAME)
  target = TwitterExtensionConfig.model_validate(installed.config).media_storage_id
  if target is None:
    return
  candidates = sorted({block_ids[item.id] for item in media if _download_url(item)})
  if candidates:
    parameters = MediaCollectionParameters(
      media_block_ids=candidates, target_storage_id=target
    )
    await JobManager.create_in_uow(
      MediaCollection.type, parameters.model_dump(mode="json"), uow=uow
    )
