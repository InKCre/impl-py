import datetime

from sqlalchemy.exc import DBAPIError

from inkcre_core.persistence.uow import statement_unit_of_work, transaction, unit_of_work
from inkcre_core.schemas.lexical_retrieval import LexicalProjection
from .repository import LexicalRepository

lexical_uow = unit_of_work(LexicalRepository)
lexical_read_uow = statement_unit_of_work(LexicalRepository)


async def store_projections(
  projections: list[LexicalProjection],
  *,
  replace_current: bool,
  rebuild_cutoff: datetime.datetime | None,
  content_pending: bool = False,
) -> int:
  """Isolate a PostgreSQL tsvector overflow without truncating searchable text."""
  async with transaction() as session:
    repository = LexicalRepository(session)

    async def write(batch: list[LexicalProjection], *, include_vector: bool = True) -> int:
      return await repository.upsert(
        batch,
        replace_current=replace_current,
        rebuild_cutoff=rebuild_cutoff,
        content_pending=content_pending,
        include_vector=include_vector,
      )

    async def store(batch: list[LexicalProjection]) -> int:
      try:
        async with session.begin_nested():
          return await write(batch)
      except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != "54000" or "tsvector" not in str(
          error.orig
        ):
          raise
      if len(batch) == 1:
        # The trigram indexes still cover the complete label and body.
        return await write(batch, include_vector=False)
      middle = len(batch) // 2
      return await store(batch[:middle]) + await store(batch[middle:])

    return await store(projections)
