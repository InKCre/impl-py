from datetime import timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlmodel import col

from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.schemas.retrieval_session import RetrievalSession


SESSION_TTL = timedelta(hours=1)


class SessionState(NamedTuple):
  turn: int
  snapshot: bytes
  projection_data: bytes


def _active(identity: UUID, version: str):
  return (
    col(RetrievalSession.id) == identity,
    col(RetrievalSession.version) == version,
    col(RetrievalSession.expires_at) > func.statement_timestamp(),
  )


class SessionRepository(Repository):
  async def load(self, identity: UUID, version: str) -> SessionState | None:
    query = select(
      col(RetrievalSession.turn),
      col(RetrievalSession.snapshot),
      col(RetrievalSession.projection_data),
    ).where(*_active(identity, version))
    row = (await self._session.execute(query)).one_or_none()
    return SessionState(*row) if row is not None else None

  async def is_active(self, identity: UUID, version: str) -> bool:
    query = select(col(RetrievalSession.id)).where(*_active(identity, version))
    return (await self._session.execute(query)).scalar_one_or_none() is not None

  async def save(
    self,
    identity: UUID,
    snapshot: bytes,
    projection_data: bytes | None,
    version: str,
    expected_turn: int | None,
  ) -> bool:
    now = func.statement_timestamp()
    expired = (
      select(col(RetrievalSession.id))
      .where(col(RetrievalSession.expires_at) <= now)
      .order_by(col(RetrievalSession.expires_at), col(RetrievalSession.id))
      .limit(100)
      .with_for_update(skip_locked=True)
    )
    if expected_turn is None:
      write = insert(RetrievalSession).values(
        id=identity,
        version=version,
        turn=1,
        expires_at=now + SESSION_TTL,
        snapshot=snapshot,
        projection_data=projection_data if projection_data is not None else b"{}",
      )
    else:
      write = (
        update(RetrievalSession)
        .where(*_active(identity, version), col(RetrievalSession.turn) == expected_turn)
        .values(turn=expected_turn + 1, expires_at=now + SESSION_TTL, snapshot=snapshot)
      )
      if projection_data is not None:
        write = write.values(projection_data=projection_data)

    saved = write.returning(col(RetrievalSession.id)).cte("saved")
    # Clean expired rows only after a successful save. Skip rows locked by other saves.
    cleanup = (
      delete(RetrievalSession)
      .where(col(RetrievalSession.id).in_(expired), select(saved.c.id).exists())
      .cte()
    )
    return (
      await self._session.execute(select(saved.c.id).add_cte(cleanup))
    ).scalar_one_or_none() is not None


session_uow = statement_unit_of_work(SessionRepository)
