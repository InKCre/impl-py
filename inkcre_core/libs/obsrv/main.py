import logging
import sys
from typing import Any
from .setting import ObsrvSetting

__all__ = ["DiagnosticLogger", "get_logger"]

LOGGER = logging.getLogger("inkcre")


class DiagnosticLogger(logging.LoggerAdapter[logging.Logger]):
  """Keep a broken formatter, filter or handler out of application control flow."""

  def __init__(self, name: str = "inkcre") -> None:
    super().__init__(logging.getLogger(name))

  def log(self, level: int, msg: object, *args: object, **kwargs: Any) -> None:
    from .telemetry import record_safely

    # Account for the adapter and record_safely when attributing the log.
    kwargs["stacklevel"] = kwargs.get("stacklevel", 1) + 2
    record_safely(self.logger.log, level, msg, *args, **kwargs)


def setup_obsrv(config: ObsrvSetting) -> logging.Logger:
  """Setup observability components."""

  LOGGER.setLevel(logging.DEBUG)

  LOGGER.handlers.clear()

  console_handler = logging.StreamHandler(sys.stdout)
  console_handler.setLevel(logging.INFO)
  console_formatter = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
  )
  console_handler.setFormatter(console_formatter)
  LOGGER.addHandler(console_handler)

  from .runtime import ObservationLogHandler

  LOGGER.addHandler(ObservationLogHandler(level=config.logging_backend_level))
  if config.logging_backend == "logtail":
    DiagnosticLogger().warning(
      "Legacy Logtail writer settings no longer select storage; configure "
      "inkcre.observability.backend and a supported read/write backend"
    )

  return LOGGER


def get_logger() -> logging.Logger:
  return LOGGER
