from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.context import current_core


def unit_of_work[R](
  factory: Callable[[AsyncSession], R],
) -> Callable[[], AbstractAsyncContextManager[R]]:
  """Resolve the active Core on entry, even for a factory shared between Peers."""

  @asynccontextmanager
  async def open_unit() -> AsyncGenerator[R, None]:
    async with current_core().sessions.begin() as session:
      yield factory(session)

  return open_unit
