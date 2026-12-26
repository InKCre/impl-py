"""Track forward movement while polling a Core startup."""

import time
from collections.abc import Mapping


DEFAULT_TOTAL_WAIT_SECONDS = 30 * 60


class StartupProgress:
  def __init__(
    self, idle_seconds: float, total_seconds: float = DEFAULT_TOTAL_WAIT_SECONDS
  ) -> None:
    self.idle_seconds = idle_seconds
    self.last_progress = time.monotonic()
    self.deadline = self.last_progress + total_seconds
    self.steps: set[tuple[str, str | None]] = set()
    self.completed: dict[str, int] = {}

  def observe(self, runtime: Mapping[str, object]) -> None:
    phase, step = runtime.get("phase"), runtime.get("step")
    advanced = False
    if isinstance(phase, str) and (step is None or isinstance(step, str)):
      milestone = (phase, step)
      if milestone not in self.steps:
        self.steps.add(milestone)
        advanced = True
    for key in ("provisioning_completed", "extensions_completed"):
      completed = runtime.get(key)
      if type(completed) is int and completed > self.completed.get(key, 0):
        self.completed[key] = completed
        advanced = True
    if advanced:
      self.last_progress = time.monotonic()

  @property
  def total_expired(self) -> bool:
    return time.monotonic() >= self.deadline

  @property
  def stalled(self) -> bool:
    return time.monotonic() - self.last_progress >= self.idle_seconds
