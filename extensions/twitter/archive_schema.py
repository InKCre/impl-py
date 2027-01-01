from __future__ import annotations

from typing import Generic, Literal, Self, TypeVar

import pydantic

from .bookmark_evidence import BookmarkSubmission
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
  bookmarks: BookmarkSubmission | None = None
  merge: Literal["explicit"] | None = None
  users: list[ArchiveUser] = pydantic.Field(default_factory=list, max_length=1000)
  posts: list[ArchivePost] = pydantic.Field(default_factory=list, max_length=1000)
  media: list[ArchiveMedia] = pydantic.Field(default_factory=list, max_length=1000)

  @pydantic.model_validator(mode="after")
  def require_explicit_clears(self) -> Self:
    if self.merge is None:
      for user in self.users:
        for profile in (user, user.verified, user.professional):
          if profile is not None and any(
            getattr(profile, field) in (None, []) for field in profile.model_fields_set
          ):
            raise ValueError("Clearing profile fields requires explicit merge")
    return self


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
