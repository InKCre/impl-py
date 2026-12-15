from __future__ import annotations

import typing

import pydantic

from app.business.source.main import SourceNotFoundError
from app.persistence.source.uow import SourceUnitOfWork, source_uow
from app.schemas.job import JobModel
from app.schemas.source import SourceModel

from .schema import FeedCollectJobConfig, FeedFamily, FeedSourceConfig
from .service import FeedCollectionService, validate_source_state


class FeedSourceMixin:
  """Concrete RSS and Atom wrappers retain their registered source types."""

  _id: int
  expected_family: FeedFamily

  async def _source(self, uow: SourceUnitOfWork, *, lock: bool) -> SourceModel:
    source = await uow.sources.get(self._id, lock=lock)
    if source is None:
      raise SourceNotFoundError(f"Source {self._id} does not exist")
    return source

  async def collect(self, job: JobModel, config: pydantic.BaseModel) -> None:
    async with source_uow() as uow:
      observed = await self._source(uow, lock=False)

    state = await FeedCollectionService(self._id, self.expected_family).collect(
      FeedSourceConfig.model_validate(observed.config),
      validate_source_state(observed.state or {}),
      job,
      typing.cast(FeedCollectJobConfig, config),
    )

    # Fetching and enrichment run outside the transaction. A late response
    # cannot advance a different subscription or rewind a newer checkpoint.
    async with source_uow() as uow:
      current = await self._source(uow, lock=True)
      if current.config != observed.config or current.state != observed.state:
        return
      proposed = state.model_dump(mode="json")
      if proposed != current.state:
        current.state = proposed
        await uow.sources.save(current)


__all__ = ["FeedSourceMixin"]
