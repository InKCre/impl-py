import asyncio
from collections.abc import Callable
from contextlib import suppress
from contextvars import copy_context
from functools import partial

from anyio import CancelScope


async def finish_in_thread[T, **P](
  function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
  """Like to_thread, but never release an owned resource while its worker uses it."""
  # Keep the executor future itself. Loop shutdown can cancel a task wrapping it.
  worker = asyncio.get_running_loop().run_in_executor(
    None, copy_context().run, partial(function, *args, **kwargs)
  )
  try:
    return await asyncio.shield(worker)
  except asyncio.CancelledError as cancelled:
    # AnyIO may cancel at every checkpoint. Direct Task.cancel() can also repeat.
    with CancelScope(shield=True):
      while not worker.done():
        with suppress(asyncio.CancelledError):
          await asyncio.wait((worker,))
    raise cancelled from worker.exception()
