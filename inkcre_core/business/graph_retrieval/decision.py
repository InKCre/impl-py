from typing import Annotated

from pydantic import Field, field_validator

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.schemas.retrieval import RetrievalContract

RETRIEVAL_CONFIG_KEY = "retrieval"


class RetrievalConfig(RetrievalContract):
  decision_model: Annotated[str, Field(pattern=r"^([1-9][0-9]{0,18})?$")] = ""

  @field_validator("decision_model")
  @classmethod
  def valid_model_id(cls, value: str) -> str:
    if value and int(value) > 2**63 - 1:
      raise ValueError("AI model ID is out of range")
    return value


RETRIEVAL_CONFIG_SCHEMA = "core.retrieval.v1"

_CONFIG = DeploymentConfig(
  RETRIEVAL_CONFIG_KEY, RETRIEVAL_CONFIG_SCHEMA, RetrievalConfig, ignore_mismatch=True
)


async def configured_decision_model() -> int | None:
  try:
    config = await _CONFIG.get()
  except Exception as error:
    raise ValueError("Retrieval decision configuration unavailable") from error
  if config is not None and config.decision_model:
    return int(config.decision_model)
  return None
