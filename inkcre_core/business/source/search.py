from __future__ import annotations

import abc
import datetime
from typing import Annotated, Literal

import pydantic

from inkcre_core.configuration import input_model
from inkcre_core.schemas.source import SourceModel


MAX_SOURCE_SEARCH_RESULTS = 20
SOURCE_SEARCH_TIMEOUT = 15
SOURCE_SEARCH_INLINE_BYTES = 12 * 1024


class SourceSearchInput(pydantic.BaseModel):
  """Common result bound plus the Source's own typed search arguments."""

  model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)

  limit: Annotated[int, pydantic.Field(strict=True, ge=1, le=MAX_SOURCE_SEARCH_RESULTS)] = (
    10
  )


class SourceTextSearchInput(SourceSearchInput):
  """Opt in to the shared lexical entry point by accepting a text query."""

  query: Annotated[
    str, pydantic.StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
  ]


class SourceSearchHit(pydantic.BaseModel):
  locator: dict[str, str | int] = pydantic.Field(min_length=1, max_length=12)
  label: str | None = pydantic.Field(default=None, max_length=512)
  excerpt: str | None = pydantic.Field(default=None, max_length=512)
  timestamp: datetime.datetime | None = None
  block: int | None = None


class SourceSearchPage(pydantic.BaseModel):
  hits: tuple[SourceSearchHit, ...] = pydantic.Field(max_length=MAX_SOURCE_SEARCH_RESULTS)
  coverage: Literal["complete", "partial"] = "complete"
  scope: str | None = pydantic.Field(default=None, max_length=512)


class SourceSearchError(RuntimeError):
  """A public error with stable, credential-free diagnostics."""

  def __init__(self, code: str, message: str) -> None:
    self.code = code
    super().__init__(message)


class SearchableSource[Input: SourceSearchInput](abc.ABC):
  """A Source registration may also publish an explicit native read operation."""

  search_input: type[Input]

  def __init_subclass__(cls, **kwargs) -> None:
    super().__init_subclass__(**kwargs)
    model = input_model(cls, SearchableSource, getattr(cls, "search_input", None))
    setattr(cls, "search_input", model)

  @abc.abstractmethod
  async def search(self, source: SourceModel, arguments: Input) -> SourceSearchPage:
    """Retrieve bounded results using the Source's configured access context."""
