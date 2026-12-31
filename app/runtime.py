from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum


class RuntimePhase(StrEnum):
  """Phases exposed by the readiness contract."""

  STARTING = "starting"
  WAITING_FOR_DATABASE = "waiting_for_database"
  READY = "ready"
  FAILED = "failed"
  STOPPING = "stopping"


@dataclass
class RuntimeStatus:
  """Mutable state owned by the application lifespan."""

  phase: RuntimePhase = RuntimePhase.STARTING
  reason: str = "runtime_bootstrap_pending"
  step: str | None = None
  extensions_completed: int = 0
  provisioning_completed: int = 0

  @property
  def ready(self) -> bool:
    return self.phase is RuntimePhase.READY

  def set(self, phase: RuntimePhase, reason: str, *, step: str | None = None) -> None:
    self.phase = phase
    self.reason = reason
    self.step = step

  def complete_provision(self) -> None:
    self.provisioning_completed += 1

  def complete_extension(self) -> None:
    self.extensions_completed += 1

  def as_dict(self) -> dict[str, str | int | None]:
    return {
      "phase": self.phase,
      "reason": self.reason,
      "step": self.step,
      "extensions_completed": self.extensions_completed,
      "provisioning_completed": self.provisioning_completed,
    }


RUNTIME_STATUS = RuntimeStatus()

_PROCESS_RESTART_REQUESTED = False
_PROCESS_RESTART_CALLBACK: Callable[[], None] | None = None


def configure_process_restart(callback: Callable[[], None]) -> None:
  global _PROCESS_RESTART_CALLBACK
  _PROCESS_RESTART_CALLBACK = callback


def request_process_restart() -> None:
  """Ask the entrypoint to replace this process after graceful shutdown."""
  global _PROCESS_RESTART_REQUESTED
  _PROCESS_RESTART_REQUESTED = True
  if _PROCESS_RESTART_CALLBACK is not None:
    _PROCESS_RESTART_CALLBACK()


def process_restart_requested() -> bool:
  return _PROCESS_RESTART_REQUESTED
