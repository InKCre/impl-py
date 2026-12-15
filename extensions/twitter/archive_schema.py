from __future__ import annotations

from typing import Generic, Literal, TypeVar

import pydantic

from .model import (
  Count,
  MediaFieldsV1,
  PostFieldsV1,
  TwitterFieldsV1,
  TwitterID as ArchiveID,
  UserFieldsV1,
)


class ArchiveUser(UserFieldsV1):
  pass


class ArchivePost(PostFieldsV1):
  pass


class ArchiveMedia(MediaFieldsV1):
  pass


class ArchiveBatch(TwitterFieldsV1):
  users: list[ArchiveUser] = pydantic.Field(default_factory=list, max_length=1000)
  posts: list[ArchivePost] = pydantic.Field(default_factory=list, max_length=1000)
  media: list[ArchiveMedia] = pydantic.Field(default_factory=list, max_length=1000)


class ArchiveQuery(TwitterFieldsV1):
  users: list[ArchiveID] = pydantic.Field(default_factory=list, max_length=1000)
  posts: list[ArchiveID] = pydantic.Field(default_factory=list, max_length=1000)
  media: list[ArchiveID] = pydantic.Field(default_factory=list, max_length=1000)


T = TypeVar("T")


class QueryResult(TwitterFieldsV1, Generic[T]):
  id: ArchiveID
  status: Literal["found", "missing", "failed"]
  data: T | None = None
  error: str | None = None


class QueryResponse(TwitterFieldsV1):
  users: list[QueryResult[ArchiveUser]]
  posts: list[QueryResult[ArchivePost]]
  media: list[QueryResult[ArchiveMedia]]


class SubmitResult(TwitterFieldsV1):
  id: ArchiveID
  status: Literal["accepted", "unchanged", "partial", "failed"]
  reason: str | None = None


class SubmitSummary(TwitterFieldsV1):
  accepted: Count
  unchanged: Count
  partial: Count
  failed: Count
  total: Count


class SubmitResponse(TwitterFieldsV1):
  summary: SubmitSummary
  users: list[SubmitResult]
  posts: list[SubmitResult]
  media: list[SubmitResult]


class SessionResponse(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", strict=True)

  authenticated: bool
  registered: bool
  username: str | None
  expires_at: str | None = None
  account_url: str | None = None


__all__ = [
  "ArchiveBatch",
  "ArchiveID",
  "ArchiveMedia",
  "ArchivePost",
  "ArchiveQuery",
  "ArchiveUser",
  "QueryResponse",
  "QueryResult",
  "SessionResponse",
  "SubmitResponse",
  "SubmitResult",
  "SubmitSummary",
]
