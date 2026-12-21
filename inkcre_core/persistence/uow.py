from collections.abc import AsyncGenerator, Callable
from asyncio import Lock
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from inkcre_core.context import current_core


class StatementScope:
  """Reuse a pooled connection for independent PostgreSQL statements."""

  def __init__(self, stack: AsyncExitStack) -> None:
    self.stack = stack
    self.connection: AsyncConnection | None = None
    self.lock = Lock()


_STATEMENT_SCOPE: ContextVar[StatementScope | None] = ContextVar(
  "statement_scope", default=None
)


@asynccontextmanager
async def statement_scope() -> AsyncGenerator[None, None]:
  async with AsyncExitStack() as stack:
    token = _STATEMENT_SCOPE.set(StatementScope(stack))
    try:
      yield
    finally:
      _STATEMENT_SCOPE.reset(token)


def statement_unit_of_work[R](
  factory: Callable[[AsyncSession], R],
) -> Callable[[], AbstractAsyncContextManager[R]]:
  """Allow one-statement reads or atomic writes to reuse a request connection."""
  transactional = unit_of_work(factory)

  @asynccontextmanager
  async def open_unit() -> AsyncGenerator[R, None]:
    scope = _STATEMENT_SCOPE.get()
    core = current_core()
    engine = core.engine
    if scope is None or engine.dialect.driver != "psycopg":
      async with transactional() as repository:
        yield repository
      return
    async with scope.lock:
      if scope.connection is None:
        raw = await scope.stack.enter_async_context(engine.connect())
        scope.connection = await raw.execution_options(isolation_level="AUTOCOMMIT")
      if scope.connection.engine is engine:
        async with core.sessions(bind=scope.connection) as session:
          yield factory(session)
        return
    async with transactional() as repository:
      yield repository

  return open_unit


def unit_of_work[R](
  factory: Callable[[AsyncSession], R],
) -> Callable[[], AbstractAsyncContextManager[R]]:
  """Resolve the active Core on entry, even for a factory shared between Peers."""

  @asynccontextmanager
  async def open_unit() -> AsyncGenerator[R, None]:
    async with current_core().sessions.begin() as session:
      yield factory(session)

  return open_unit
