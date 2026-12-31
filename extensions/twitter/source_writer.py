from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.relation import RelationCreateForm

from .model import TwitterBatch, TwitterIdentity
from .reconcile import persist_twitter


async def persist_bookmarks(
  batch: TwitterBatch,
  primary_post_ids: tuple[str, ...],
  bookmark_user_id: str,
  graph: GraphUnitOfWork,
) -> None:
  """Add positive history in the caller-owned graph transaction.

  The actor belongs to this fetch, not the Source's current authorization or a
  captured Post's author. Only selected, captured primary Posts are Bookmarks;
  reconciliation identities and changed records cannot establish membership.
  Source row locking and cursor changes belong to the caller; this writer does
  not create or refresh Source anchors or write Source provenance.
  """
  actor = TwitterIdentity(id=bookmark_user_id)
  if not primary_post_ids:
    return
  result = await persist_twitter(
    batch,
    graph,
    text_policy="supplement",
    user_identities=(actor,),
    primary_post_ids=primary_post_ids,
  )
  actor_id = result.block_ids["users"][actor.id]
  targets = {result.block_ids["posts"][native_id] for native_id in primary_post_ids}
  existing = await graph.relations.get_outgoing_many(
    (actor_id,), to_ids=targets, content="bookmarks"
  )
  await graph.relations.create_many(
    RelationCreateForm(from_block_id=actor_id, to_block_id=target, content="bookmarks")
    for target in sorted(targets - {edge.to_block_id for edge in existing})
  )
