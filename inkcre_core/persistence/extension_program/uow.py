"""One PostgreSQL transaction for host calls and the action receipt."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text

from inkcre_core.context import current_core
from inkcre_core.persistence.deployment_config.repository import DeploymentConfigRepository
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork

LOCK_TIMEOUT_MS = 10_000


@dataclass(frozen=True)
class ProgramTransaction:
  graph: GraphUnitOfWork
  receipts: DeploymentConfigRepository


@asynccontextmanager
async def program_transaction(
  *, writable: bool
) -> AsyncGenerator[ProgramTransaction, None]:
  async with current_core().sessions.begin() as session:
    if writable:
      # Outlast one action over a slow database link, so a retry can return its receipt.
      await session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
    else:
      await session.execute(
        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
      )
    yield ProgramTransaction(
      GraphUnitOfWork.from_session(session, None), DeploymentConfigRepository(session)
    )
