from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, func, insert, select
from sqlmodel import col
from inkcre_core.schemas.retrieval_session import RetrievalSession

from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.persistence.repository import Repository


class SessionRepository(Repository):
  async def load(self, identity: UUID, version: str) -> tuple[bytes, bytes] | None:
    query = select(
      col(RetrievalSession.snapshot), col(RetrievalSession.projection_data)
    ).where(
      col(RetrievalSession.id) == identity,
      col(RetrievalSession.version) == version,
      col(RetrievalSession.expires_at) > func.statement_timestamp(),
    )
    row = (await self._session.execute(query)).one_or_none()
    return (row.snapshot, row.projection_data) if row is not None else None

  async def save(
    self,
    identity: UUID,
    snapshot: bytes,
    projection_data: bytes,
    version: str,
    ttl: timedelta,
  ) -> None:
    now = func.statement_timestamp()
    expired = (
      select(col(RetrievalSession.id))
      .where(col(RetrievalSession.expires_at) <= now)
      .order_by(col(RetrievalSession.expires_at))
      .limit(100)
    )
    cleanup = delete(RetrievalSession).where(col(RetrievalSession.id).in_(expired)).cte()
    statement = (
      insert(RetrievalSession)
      .values(
        id=identity,
        version=version,
        expires_at=now + ttl,
        snapshot=snapshot,
        projection_data=projection_data,
      )
      .add_cte(cleanup)
    )
    await self._session.execute(statement)


session_uow = statement_unit_of_work(SessionRepository)
