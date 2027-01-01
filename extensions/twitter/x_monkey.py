from __future__ import annotations

import pydantic
from pydantic import JsonValue

from .archive_schema import (
  ArchiveBatch,
  ArchiveMedia,
  ArchivePost,
  ArchiveQuery,
  ArchiveUser,
  QueryResponse,
  SubmitResponse,
  SubmitResult,
  SubmitSummary,
)
from inkcre_core.persistence.info_base.uow import graph_uow
from .bookmark_evidence import BookmarkSubmission, record_bookmarks
from .model import TwitterBatch, TwitterRecord, TwitterIdentity
from .reconcile import (
  KINDS,
  TwitterReadResult,
  TwitterWriteResult,
  read_twitter,
  write_twitter,
  persist_twitter,
)


WIRE_MODELS = {"users": ArchiveUser, "posts": ArchivePost, "media": ArchiveMedia}


def decode_submission(batch: ArchiveBatch) -> TwitterBatch:
  """Map accepted provider facts without manufacturing absent values."""
  return TwitterBatch.model_validate(
    batch.model_dump(mode="json", exclude_unset=True, exclude={"merge", "bookmarks"})
  )


def export_record(kind: str, record: TwitterRecord) -> JsonValue:
  """Project native facts into the supported wire version, then validate that DTO."""
  model = WIRE_MODELS[kind]
  projected = model.model_validate(
    record.model_dump(mode="json", exclude_unset=True, exclude_none=kind != "users"),
    extra="ignore",
  )
  return projected.model_dump(mode="json", exclude_unset=True)


def encode_submission(batch: ArchiveBatch, result: TwitterWriteResult) -> SubmitResponse:
  results = {
    kind: [
      SubmitResult(
        id=record.id,
        status="unchanged",
        reason="Profile not saved. Submit users separately to save profiles.",
      )
      if kind == "users" and (batch.posts or batch.media)
      else SubmitResult(
        id=record.id,
        status="accepted" if (kind, record.id) in result.changed else "unchanged",
      )
      for record in getattr(batch, kind)
    ]
    for kind in KINDS
  }
  total = sum(len(items) for items in results.values())
  accepted = sum(item.status == "accepted" for items in results.values() for item in items)
  return SubmitResponse(
    summary=SubmitSummary(
      total=total, accepted=accepted, unchanged=total - accepted, partial=0, failed=0
    ),
    **results,
  )


def encode_query(query: ArchiveQuery, result: TwitterReadResult) -> QueryResponse:
  results: dict[str, list[dict[str, JsonValue]]] = {kind: [] for kind in KINDS}
  for kind in KINDS:
    for native_id in getattr(query, kind):
      key = (kind, native_id)
      item: dict[str, JsonValue] = {"id": native_id, "status": "missing"}
      record = result.records.get(key)
      if key in result.invalid:
        item.update(status="failed", error="Stored archive record is invalid")
      elif record is not None:
        try:
          data = export_record(kind, record)
        except pydantic.ValidationError:
          item.update(status="failed", error="Stored record cannot use this archive format")
        else:
          item.update(status="found", data=data)
      results[kind].append(item)
  return QueryResponse.model_validate(results)


def archive_bookmarks(
  batch: ArchiveBatch, bookmark_user_id: str | None
) -> BookmarkSubmission | None:
  # An explicit list knows the selection, even if a quoted post was also selected.
  if batch.bookmarks is not None or not bookmark_user_id or not batch.posts:
    return batch.bookmarks
  from .api import _observed_at

  # x-monkey attaches quotes and reposts recursively, but not reply parents.
  attached = {post.repostOf for post in batch.posts}
  attached.update(post.quote.postId for post in batch.posts if post.quote)
  selected = list(dict.fromkeys(post.id for post in batch.posts if post.id not in attached))
  if not selected:
    return None
  return BookmarkSubmission(
    actorId=bookmark_user_id, kind="page", postIds=selected, observedAt=_observed_at()
  )


async def submit_archive(
  batch: ArchiveBatch, *, bookmark_user_id: str | None = None
) -> SubmitResponse:
  native = decode_submission(batch)
  observation = archive_bookmarks(batch, bookmark_user_id)
  if observation is None:
    return encode_submission(batch, await write_twitter(native))
  async with graph_uow(admit_jobs=True) as graph:
    result = await persist_twitter(
      native,
      graph,
      user_identities=[TwitterIdentity(id=observation.actorId)],
      post_identities=[TwitterIdentity(id=key) for key in observation.postIds]
      if observation.kind != "removed"
      else (),
    )
    await record_bookmarks(
      graph,
      result.block_ids["users"][observation.actorId],
      result.block_ids["posts"],
      observation,
    )
  return encode_submission(batch, result)


async def query_archive(query: ArchiveQuery) -> QueryResponse:
  identities = {(kind, native_id) for kind in KINDS for native_id in getattr(query, kind)}
  return encode_query(query, await read_twitter(identities))
