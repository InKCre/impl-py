import logging
import sys
from .setting import ObsrvSetting

__all__ = ["get_logger"]

LOGGER = logging.getLogger("inkcre")


def setup_obsrv(config: ObsrvSetting) -> logging.Logger:
  """Setup observability components."""

  global LOGGER
  LOGGER = logging.getLogger("inkcre")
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
    LOGGER.warning(
      "Legacy Logtail writer settings no longer select storage; configure "
      "inkcre.observability.backend and a supported read/write backend"
    )

  return LOGGER


def get_logger() -> logging.Logger:
  """Get the application logger instance.

  Returns:
      Logger instance for the application
  """
  global LOGGER
  return LOGGER
