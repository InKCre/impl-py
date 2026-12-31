import contextlib
from typing import LiteralString, cast

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
from pydantic_core import InitErrorDetails, PydanticCustomError


def validation_lines(
  error: pydantic.ValidationError, *prefix: str | int
) -> list[InitErrorDetails]:
  """Keep custom errors when adding a path or distinguishing method input."""
  lines: list[InitErrorDetails] = []
  for item in error.errors():
    line = InitErrorDetails(
      type=item["type"], loc=(*prefix, *item["loc"]), input=item["input"]
    )
    if "url" not in item:
      # Only the validator supplies the code. The rendered message may contain
      # user values, so pass it as a value, never as another format template.
      line["type"] = PydanticCustomError(
        cast(LiteralString, item["type"]),
        "{message}",
        {**item.get("ctx", {}), "message": item["msg"]},
      )
    elif "ctx" in item:
      line["ctx"] = item["ctx"]
    lines.append(line)
  return lines


@contextlib.contextmanager
def input_path(*prefix: str | int):
  """Attach a form nesting path to native errors without validating again."""
  try:
    yield
  except pydantic.ValidationError as error:
    raise pydantic.ValidationError.from_exception_data(
      error.title, validation_lines(error, *prefix), hide_input=True
    ) from error
  except jsonschema.ValidationError as error:
    raise jsonschema.ValidationError(
      error.message,
      validator=error.validator,
      validator_value=error.validator_value,
      instance=error.instance,
      schema=error.schema,
      path=(*prefix, *error.absolute_path),
      schema_path=error.absolute_schema_path,
    ) from error
