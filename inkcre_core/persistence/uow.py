from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.context import current_core


@asynccontextmanager
async def transaction(
  *, repeatable_read: bool = False
) -> AsyncGenerator[AsyncSession, None]:
  """Open one Core-owned transaction and attach its optional commit observer."""
  core = current_core()
  async with core.sessions.begin() as session:
    if core.on_transaction is not None:
      core.on_transaction(session)
    if repeatable_read:
      await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    yield session


def statement_unit_of_work[R](
  factory: Callable[[AsyncSession], R],
) -> Callable[[], AbstractAsyncContextManager[R]]:
  """Run one read or atomic write without a separate PostgreSQL transaction."""
  transactional = unit_of_work(factory)

  @asynccontextmanager
  async def open_unit() -> AsyncGenerator[R, None]:
    sessions = current_core().statement_sessions
    if sessions is None:
      async with transactional() as repository:
        yield repository
      return
    async with sessions() as session:
      yield factory(session)

  return open_unit


def unit_of_work[R](factory: Callable[[AsyncSession], R]):
  """Resolve the active Core on entry, even for a factory shared between Peers."""

  @asynccontextmanager
  async def open_unit(*, repeatable_read: bool = False) -> AsyncGenerator[R, None]:
    async with transaction(repeatable_read=repeatable_read) as session:
      yield factory(session)

  return open_unit
