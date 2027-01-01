"""Ordered X observations live alongside, never in place of, positive history."""

from datetime import UTC, datetime
from typing import Literal, Self

import pydantic

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel
from .model import TwitterID, ObservedAt

PREFIX = "extensions.twitter.bookmarks.v1:"


class BookmarkObservation(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", strict=True)

  kind: Literal["history", "page", "complete", "removed"]
  postIds: list[TwitterID]
  observedAt: ObservedAt | None = None
  offset: int | None = pydantic.Field(default=None, ge=0)

  @pydantic.model_validator(mode="after")
  def validate_scope(self) -> Self:
    if self.kind != "history" and self.observedAt is None:
      raise ValueError("Live observations require their original observation time")
    if self.kind != "page" and self.offset is not None:
      raise ValueError("Only a page may start at an offset")
    if not self.postIds and self.kind != "complete":
      raise ValueError("Only an explicitly complete snapshot may be empty")
    if len(self.postIds) != len(set(self.postIds)):
      raise ValueError("Duplicate bookmark in a single observation")
    return self

  @property
  def instant(self) -> datetime:
    return (
      datetime.fromisoformat(self.observedAt)
      if self.observedAt
      else datetime.min.replace(tzinfo=UTC)
    )


class BookmarkSubmission(BookmarkObservation):
  actorId: TwitterID


async def record_bookmarks(
  graph: GraphUnitOfWork,
  actor: int,
  posts: dict[str, int],
  observation: BookmarkObservation,
) -> None:
  """Caller owns the Twitter write lock. The self-edge is one ordered observation."""
  if observation.kind != "removed":
    targets = {posts[key] for key in observation.postIds}
    targets.difference_update(
      edge.to_
      for edge in await graph.relations.get_outgoing_many(
        (actor,), to_ids=targets, content="bookmarks"
      )
    )
    await graph.relations.create_many(
      RelationCreateForm(from_=actor, to_=target, content="bookmarks")
      for target in sorted(targets)
    )
  value = PREFIX + observation.model_dump_json(exclude_none=True, exclude={"actorId"})
  if not await graph.relations.get_outgoing_many((actor,), to_ids=(actor,), content=value):
    await graph.relations.create_many(
      [RelationCreateForm(from_=actor, to_=actor, content=value)]
    )


def bookmark_page(edges: tuple[RelationModel, ...], offset: int, limit: int) -> dict:
  """Resolve each item by observation time. Never give a partial tail a global rank."""
  captures = []
  for edge in edges:
    if edge.from_ != edge.to_ or not edge.content.startswith(PREFIX):
      continue
    captures.append(
      (BookmarkObservation.model_validate_json(edge.content[len(PREFIX) :]), edge.id)
    )
  captures.sort(
    key=lambda pair: (
      pair[0].kind != "history",
      pair[0].instant,
      -(pair[0].offset or 0),
      pair[1] or 0,
    ),
    reverse=True,
  )
  complete_at = None
  seen: set[str] = set()
  items = []
  for capture, _ in captures:
    for index, post in enumerate(capture.postIds):
      if post in seen:
        continue
      seen.add(post)
      if capture.kind == "removed":
        state = "removed"
      elif complete_at:
        state = "absent"
      elif capture.kind == "history":
        state = "historical"
      else:
        state = "present"
      items.append(
        dict(
          post_id=post,
          state=state,
          observed_at=complete_at if state == "absent" else capture.observedAt,
          position=None
          if state in ("removed", "absent")
          or (capture.kind == "page" and capture.offset is None)
          else (capture.offset or 0) + index + 1,
          scope=capture.kind,
        )
      )
    if capture.kind == "complete" and complete_at is None:
      complete_at = capture.observedAt
  items.sort(key=lambda item: item["state"] != "present")
  return dict(
    items=items[offset : offset + limit],
    total=len(items),
    complete_at=complete_at,
    next_offset=offset + limit if len(items) > offset + limit else None,
  )
