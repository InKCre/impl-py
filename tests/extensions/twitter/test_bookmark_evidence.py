import pydantic
import pytest

from extensions.twitter.bookmark_evidence import PREFIX, BookmarkObservation, bookmark_page
from extensions.twitter.archive_schema import ArchiveBatch
from extensions.twitter.x_monkey import decode_submission
from inkcre_core.schemas.info_base.relation import RelationModel


def test_live_order_is_independent_of_history_replay_and_partial_absence():
  def capture(day, kind, ids, offset=None):
    body = BookmarkObservation(
      kind=kind, postIds=ids, observedAt=f"2026-11-{day:02}T00:00:00Z", offset=offset
    )
    return RelationModel(from_=7, to_=7, content=PREFIX + body.model_dump_json())

  edges = (
    capture(1, "page", ["3", "4", "5"], 0),
    capture(2, "complete", ["5", "4"]),
    capture(3, "page", ["1", "8"], 0),
    capture(4, "removed", ["5"]),
    capture(5, "history", ["5", "2", "3"]),
  )
  data = bookmark_page(edges, 0, 2)
  assert [(v["post_id"], v["position"]) for v in data["items"]] == [("1", 1), ("8", 2)]
  assert data["next_offset"] == 2
  tail = bookmark_page(edges, 2, 10)
  assert {v["post_id"]: v["state"] for v in tail["items"]} == {
    "4": "present",
    "5": "removed",
    "3": "absent",
    "2": "absent",
  }
  assert tail["next_offset"] is None


def test_archive_bookmarks_require_explicit_scope_and_native_actor():
  base = {
    "actorId": "111",
    "kind": "page",
    "postIds": ["91", "5"],
    "observedAt": "2026-11-10T00:00:00Z",
  }
  for change in (
    {"actorId": "@aaa"},
    {"postIds": ["1", "1"]},
    {"postIds": []},
    {"observedAt": None},
  ):
    with pytest.raises(pydantic.ValidationError):
      ArchiveBatch.model_validate({"bookmarks": base | change})
  batch = ArchiveBatch.model_validate({"bookmarks": base, "merge": "explicit"})
  assert decode_submission(batch).posts == []


def test_x_monkey_bookmark_mode_is_opt_in_and_excludes_only_attached_posts():
  from extensions.twitter import TwitterExtensionConfig
  from extensions.twitter.x_monkey import archive_bookmarks

  common = dict(authorId="8", createdAt="2026-12-01T00:00:00Z")
  batch = ArchiveBatch.model_validate(
    {
      "posts": [
        {**common, "id": "1", "quote": {"postId": "2"}, "replyTo": {"postId": "4"}},
        {**common, "id": "2", "repostOf": "3"},
        {**common, "id": "3"},
        {**common, "id": "4"},
      ]
    }
  )
  assert (
    archive_bookmarks(batch, TwitterExtensionConfig().x_monkey_bookmark_user_id) is None
  )
  with pytest.raises(pydantic.ValidationError):
    TwitterExtensionConfig.model_validate({"x_monkey_bookmark_user_id": "@alice"})
  config = TwitterExtensionConfig.model_validate({"x_monkey_bookmark_user_id": "123"})
  result = archive_bookmarks(batch, config.x_monkey_bookmark_user_id)
  assert result and result.postIds == ["1", "4"] and result.actorId == "123"
  assert result.offset is None
  assert archive_bookmarks(ArchiveBatch(), "123") is None
  explicit = ArchiveBatch.model_validate(
    {"bookmarks": {"kind": "history", "actorId": "9", "postIds": ["2"]}}
  )
  assert archive_bookmarks(explicit, "123") == explicit.bookmarks
