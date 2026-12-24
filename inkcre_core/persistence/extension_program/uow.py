"""One PostgreSQL transaction for the host calls of one program."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import text

from inkcre_core.context import current_core
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork

LOCK_TIMEOUT_MS = 10_000


@asynccontextmanager
async def program_transaction(*, writable: bool) -> AsyncGenerator[GraphUnitOfWork, None]:
  async with current_core().sessions.begin() as session:
    if writable:
      # Outlast one action over a slow database link before reporting it as busy.
      await session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
    else:
      await session.execute(
        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
      )
    yield GraphUnitOfWork.from_session(session, None)
