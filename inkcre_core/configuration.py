from collections.abc import Mapping
from types import get_original_bases
import typing

import pydantic


ConfigModelT = typing.TypeVar("ConfigModelT", bound=pydantic.BaseModel)
PERSIST_CONFIG_SECRETS = "persist_config_secrets"


def declared_models(cls: type, base: type) -> tuple[type[pydantic.BaseModel], ...]:
  """Read the declared model types of the specified base, skipping unrelated mixins."""
  for parent in get_original_bases(cls):
    if typing.get_origin(parent) is base:
      return typing.get_args(parent)
  return ()


def input_model(
  cls: type, base: type, explicit: type[pydantic.BaseModel] | None
) -> type[pydantic.BaseModel]:
  """Resolve a single input, including inherited and pre-generic registrations."""
  for parent in cls.__mro__:
    if models := declared_models(parent, base):
      (expected,) = models
      if explicit is not None and not issubclass(explicit, expected):
        raise TypeError(f"{cls.__qualname__} expects {expected.__name__}")
      return explicit or expected
  if explicit is None:
    raise TypeError(f"{cls.__qualname__} requires an input model")
  return explicit


class ConfigContract(typing.Generic[ConfigModelT]):
  """Apply one Pydantic model as a complete configuration contract.

  This abstraction deliberately has no persistence, registry, key, or live-update
  behavior. Those consequences remain with the domain that owns the config.
  """

  def __init__(self, model: type[ConfigModelT]) -> None:
    self.model = model

  def validate(
    self,
    value: ConfigModelT | Mapping[str, typing.Any],
  ) -> ConfigModelT:
    """Validate new input; pass an already constructed target model through.

    Passing a model back through Pydantic can rerun its model validators.
    Typed callers have already crossed that boundary; persistence consumers may
    still use one native model construction to restore nested Python types.
    """
    if isinstance(value, self.model):
      return value
    return self.model.model_validate(value)

  def normalize(
    self,
    value: ConfigModelT | Mapping[str, typing.Any],
  ) -> dict[str, typing.Any]:
    """Return the complete value in JSON-compatible canonical form."""
    return self.validate(value).model_dump(mode="json")

  def prepare_patch(
    self,
    current: ConfigModelT | Mapping[str, typing.Any],
    patch: Mapping[str, typing.Any],
  ) -> ConfigModelT:
    """Shallow-merge a patch and validate the resulting complete value."""
    candidate = (
      current.model_dump(mode="json")
      if isinstance(current, pydantic.BaseModel)
      else dict(current)
    )
    candidate.update(patch)
    return self.validate(candidate)

  def json_schema(self) -> dict[str, typing.Any]:
    """Project the model's JSON Schema for UI or protocol discovery."""
    return self.model.model_json_schema()
