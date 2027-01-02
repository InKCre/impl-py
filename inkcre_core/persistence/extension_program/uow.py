"""One PostgreSQL transaction for the host calls of one program."""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from inkcre_core.libs.obsrv.telemetry import operation

from sqlalchemy import text

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.persistence.uow import transaction

LOCK_TIMEOUT_MS = 10_000


@asynccontextmanager
async def program_transaction(*, writable: bool) -> AsyncGenerator[GraphUnitOfWork, None]:
  async with AsyncExitStack() as timing, transaction() as session:
    if writable:
      # Outlast one action over a slow database link before reporting it as busy.
      await session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
    else:
      await session.execute(
        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
      )
    yield GraphUnitOfWork.from_session(session, None)
    if writable:
      # Enter only after the program returned. Exit after the encompassing COMMIT.
      timing.enter_context(operation("extension.commit"))
