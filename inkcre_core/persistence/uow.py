from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.context import current_core


@asynccontextmanager
async def transaction() -> AsyncGenerator[AsyncSession, None]:
  """Open one Core-owned transaction and attach its optional commit observer."""
  core = current_core()
  async with AsyncExitStack() as abort, core.sessions.begin() as session:
    if core.on_transaction is not None:
      core.on_transaction(session)
    session.info["abort_cleanup"] = abort
    yield session
    # A failed COMMIT acknowledgement may still mean success. Never remove
    # adopted external objects once the transaction body has completed.
    abort.pop_all()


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


def unit_of_work[R](
  factory: Callable[[AsyncSession], R],
) -> Callable[[], AbstractAsyncContextManager[R]]:
  """Resolve the active Core on entry, even for a factory shared between Peers."""

  @asynccontextmanager
  async def open_unit() -> AsyncGenerator[R, None]:
    async with transaction() as session:
      yield factory(session)

  return open_unit
