"""Environment file selection shared by host tools and telemetry."""

import os
from typing import Self

from pydantic_settings import BaseSettings, SettingsConfigDict


def env_file() -> str | None:
  return os.getenv("INKCRE_ENV_FILE", ".env") or None


class EnvironmentSettings(BaseSettings):
  model_config = SettingsConfigDict(
    env_file=env_file(),
    env_file_encoding="utf-8",
    extra="ignore",
    hide_input_in_errors=True,
  )

  @classmethod
  def from_environment(cls) -> Self:
    # Resolve again at call time for tools selecting an isolated environment after import.
    return cls(_env_file=env_file())
