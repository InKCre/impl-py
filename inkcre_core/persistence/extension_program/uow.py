"""One PostgreSQL transaction for host calls and the action receipt."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text

from inkcre_core.context import current_core
from inkcre_core.persistence.deployment_config.repository import DeploymentConfigRepository
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork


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
      # Multiple books may be touched. Cap contention with other scripts and REST.
      await session.execute(text("SET LOCAL lock_timeout = '2s'"))
    else:
      await session.execute(
        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
      )
    yield ProgramTransaction(
      GraphUnitOfWork.from_session(session, None), DeploymentConfigRepository(session)
    )
