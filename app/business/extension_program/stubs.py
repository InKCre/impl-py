"""Render the same model schemas that validate host calls as Python stubs."""

import re
from typing import Any

from .contract import ExtensionProgram

_PRIMITIVES = {
  "string": "str",
  "integer": "int",
  "boolean": "bool",
  "number": "float",
  "null": "None",
}


def _type(schema: dict[str, Any]) -> str:
  if ref := schema.get("$ref"):
    return ref.rsplit("/", 1)[-1]
  if alternatives := schema.get("anyOf") or schema.get("oneOf"):
    return " | ".join(_type(item) for item in alternatives)
  if "const" in schema or "enum" in schema:
    return (
      "Literal[" + ", ".join(map(repr, schema.get("enum", [schema.get("const")]))) + "]"
    )
  kind = schema.get("type")
  if kind == "array":
    return f"list[{_type(schema.get('items', {}))}]"
  if kind == "object":
    return "dict[str, Any]"
  return _PRIMITIVES.get(kind, "Any") if isinstance(kind, str) else "Any"


def _definition(name: str, schema: dict[str, Any]) -> str:
  if "properties" not in schema:
    return f"{name} = {_type(schema)}"
  required = set(schema.get("required", []))
  fields = []
  for key, value in schema["properties"].items():
    hint = _type(value)
    if key not in required:
      hint = f"NotRequired[{hint}]"
    fields.append(f"  {key!r}: {hint},")
  return "\n".join([f"{name} = TypedDict({name!r}, {{", *fields, "})"])


def extension_stub(name: str, program: ExtensionProgram, *, writable: bool) -> str:
  definitions: dict[str, dict] = {}
  signatures = []
  for function in program.functions:
    if function.writes and not writable:
      continue
    input_schema = function.input.model_json_schema()
    output_schema = function.output.json_schema(mode="serialization")
    for schema in (input_schema, output_schema):
      definitions.update(schema.get("$defs", {}))
    input_name = re.sub(r"\W", "_", function.input.__name__)
    definitions[input_name] = input_schema
    if "properties" in output_schema:
      output_name = re.sub(r"\W", "_", output_schema["title"])
      definitions[output_name] = output_schema
    else:
      output_name = _type(output_schema)
    access = "write" if function.writes else "read"
    signatures.append(
      f"# {access}: {function.description}\n"
      f"def {name}_{function.name}(args: {input_name}) -> {output_name}: ..."
    )
  return "\n\n".join(
    [
      "from typing import Any, Literal, NotRequired, TypedDict",
      *(_definition(key, value) for key, value in definitions.items()),
      *signatures,
    ]
  )
