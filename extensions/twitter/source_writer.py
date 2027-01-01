from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from .bookmark_evidence import BookmarkObservation, record_bookmarks

from .model import TwitterBatch, TwitterIdentity
from .reconcile import persist_twitter


async def persist_bookmarks(
  batch: TwitterBatch,
  bookmark_user_id: str,
  graph: GraphUnitOfWork,
  *,
  observation: BookmarkObservation,
) -> None:
  """Add positive history in the caller-owned graph transaction.

  The actor belongs to this fetch, not the Source's current authorization or a
  captured Post's author. Only selected, captured primary Posts are Bookmarks;
  reconciliation identities and changed records cannot establish membership.
  Source row locking and cursor changes belong to the caller; this writer does
  not create or refresh Source anchors or write Source provenance.
  """
  primary_post_ids = observation.postIds
  actor = TwitterIdentity(id=bookmark_user_id)
  if not set(primary_post_ids) <= {post.id for post in batch.posts}:
    raise ValueError("Bookmark primary IDs must have captured Post records")
  if not primary_post_ids:
    return
  result = await persist_twitter(
    batch, graph, text_policy="supplement", user_identities=(actor,)
  )
  actor_id = result.block_ids["users"][actor.id]
  await record_bookmarks(
    graph,
    actor_id,
    result.block_ids["posts"],
    observation,
  )
