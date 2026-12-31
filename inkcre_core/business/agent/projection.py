import pydantic

from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.info_base.block import CONTENT_VALUE


BINARY_RESULT_ERROR = "Binary values are unavailable through JSON Agent Tools"
_JSON_ADAPTER = pydantic.TypeAdapter(JSONValue)


def project_json(value: object) -> JSONValue:
  """Reject binary Tool results before JSON can coerce them to text."""
  if _contains_bytes(CONTENT_VALUE.dump_python(value)):
    raise TypeError(BINARY_RESULT_ERROR)
  return _JSON_ADAPTER.validate_python(CONTENT_VALUE.dump_python(value, mode="json"))


def _contains_bytes(value: object) -> bool:
  if isinstance(value, bytes):
    return True
  if isinstance(value, dict):
    return any(_contains_bytes(item) for item in value.values())
  if isinstance(value, list | tuple | set | frozenset):
    return any(_contains_bytes(item) for item in value)
  return False
