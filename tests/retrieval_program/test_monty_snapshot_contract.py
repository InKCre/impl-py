"""Pins the pydantic-monty snapshot format that projection release relies on.

pydantic-monty exposes no public API to enumerate live objects or host
resources, so RetrievalHost.changed_projections scans the post-GC idle dump
for projection handles. That is a contract with Monty's concrete dump format,
not with its public API: reachable bytes must appear verbatim and unreachable
ones, cycles included, must be absent. Re-verify before upgrading Monty.
"""

from typing import Any

from pydantic_monty import AsyncMonty, __version__ as MONTY_VERSION

from inkcre_core.business.retrieval_program import LIMITS
from inkcre_core.business.retrieval_program.host import (
  PROJECTION_HANDLE,
  PROJECTION_KEYS,
)

KEYS = {name: name * 32 for name in "abc"}


def live_keys(dump: bytes) -> set[str]:
  return {key.decode("ascii") for key in PROJECTION_KEYS.findall(dump)}


def test_idle_dump_lists_exactly_the_reachable_handles(async_runner):
  assert MONTY_VERSION == "1.7.0", "re-verify this contract before upgrading Monty"

  async def run():
    handles: dict[str, Any] = {
      name: PROJECTION_HANDLE + key.encode("ascii") for name, key in KEYS.items()
    }
    async with AsyncMonty(max_processes=1) as pool:
      async with pool.checkout(script_name="contract.py", limits=LIMITS) as session:
        await session.feed_run(
          "def keep(value):\n  return lambda: value\n"
          "held = keep(a)\n"
          "box = {'nested': [(b, 1)]}\n"
          "cycle = [c]\n"
          "cycle.append(cycle)\n"
          "a = b = c = None\n",
          inputs=handles,
        )
        first = await session.dump()
        assert live_keys(first) == set(KEYS.values())

      # A restored session keeps the same reachable handles.
      async with pool.checkout(script_name="contract.py", limits=LIMITS) as session:
        await session.load_session(first)
        assert live_keys(await session.dump()) == set(KEYS.values())
        await session.feed_run("held = None\ncycle = None\n")
        assert live_keys(await session.dump()) == {KEYS["b"]}
        await session.feed_run("box = None\n")
        assert live_keys(await session.dump()) == set()

  async_runner.run(run())
