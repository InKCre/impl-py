from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, select
from sqlmodel import col
from inkcre_core.schemas.retrieval_session import RetrievalSession

from inkcre_core.persistence.uow import unit_of_work
from inkcre_core.persistence.repository import Repository


class SessionRepository(Repository):
  async def load(self, identity: UUID, version: str) -> tuple[bytes, bytes] | None:
    row = await self._session.get(RetrievalSession, identity)
    if row is None or row.version != version or row.expires_at <= await self.database_now():
      return None
    return row.snapshot, row.projection_data

  async def save(
    self,
    identity: UUID,
    snapshot: bytes,
    projection_data: bytes,
    version: str,
    ttl: timedelta,
  ) -> None:
    now = await self.database_now()
    expired = (
      select(col(RetrievalSession.id))
      .where(col(RetrievalSession.expires_at) <= now)
      .order_by(col(RetrievalSession.expires_at))
      .limit(100)
    )
    await self._session.execute(
      delete(RetrievalSession).where(col(RetrievalSession.id).in_(expired))
    )
    row = RetrievalSession(
      id=identity,
      version=version,
      expires_at=now + ttl,
      snapshot=snapshot,
      projection_data=projection_data,
    )
    self._session.add(row)


session_uow = unit_of_work(SessionRepository)
