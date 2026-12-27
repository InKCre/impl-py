import dataclasses

import pydantic

from inkcre_core.schemas.ai import JSONValue


_VALUE = pydantic.TypeAdapter(object)
_JSON_ADAPTER = pydantic.TypeAdapter(JSONValue)


def project_json(value: object) -> JSONValue:
  """Project ordinary domain values without admitting binary Tool results."""
  if _contains_bytes(value):
    raise TypeError("Binary values are unavailable through JSON Agent Tools")
  if isinstance(value, pydantic.BaseModel):
    projected = value.model_dump(mode="json")
  elif dataclasses.is_dataclass(value) and not isinstance(value, type):
    projected = dataclasses.asdict(value)
  else:
    projected = _VALUE.dump_python(value, mode="json")
  return _JSON_ADAPTER.validate_python(projected)


def projection_fields(value: object) -> dict[object, object] | None:
  """Read the declared fields before serialization, retaining raw binary values."""
  if isinstance(value, dict):
    return value
  if isinstance(value, pydantic.BaseModel):
    return {key: getattr(value, key) for key in type(value).model_fields}
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
  return None


def _contains_bytes(value: object) -> bool:
  if isinstance(value, bytes):
    return True
  if (fields := projection_fields(value)) is not None:
    return any(_contains_bytes(item) for item in fields.values())
  if isinstance(value, list | tuple | set | frozenset):
    return any(_contains_bytes(item) for item in value)
  return False
