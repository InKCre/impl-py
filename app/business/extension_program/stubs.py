"""Render the model schemas that validate host calls as compact Python stubs."""

from keyword import iskeyword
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
    patterns = schema.get("patternProperties", {})
    values = next(iter(patterns.values()), schema.get("additionalProperties"))
    return f"dict[str, {_type(values) if isinstance(values, dict) else 'Any'}]"
  return _PRIMITIVES.get(kind, "Any") if isinstance(kind, str) else "Any"


def _definition(name: str, schema: dict[str, Any]) -> str:
  if "properties" not in schema:
    return f"{name} = {_type(schema)}"
  required = set(schema.get("required", []))
  fields = {}
  for key, value in schema["properties"].items():
    hint = _type(value)
    fields[key] = hint if key in required else f"NotRequired[{hint}]"
  if any(not key.isidentifier() or iskeyword(key) for key in fields):
    items = ", ".join(f"{key!r}: {hint}" for key, hint in fields.items())
    return f"{name} = TypedDict({name!r}, {{{items}}})"
  body = "\n".join(f"  {key}: {hint}" for key, hint in fields.items()) or "  pass"
  return f"class {name}(TypedDict):\n{body}"


def extension_stub(
  name: str,
  program: ExtensionProgram,
  *,
  writable: bool,
  overview: bool = False,
) -> str:
  prefix = name.replace("-", "_")
  definitions: dict[str, dict] = {}
  reads = []
  writes = []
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
    default = "" if input_schema.get("required") else " = ..."
    signature = (
      f"def {prefix}_{function.name}(args: {input_name}{default}) -> {output_name}: ..."
    )
    if function.description:
      signature += f"  # {function.description}"
    (writes if function.writes else reads).append(signature)
  signatures = "\n".join(
    [*reads, *(["", "# run_extension_action only", *writes] if writes else [])]
  )
  types = "\n".join(_definition(key, value) for key, value in definitions.items())
  # Keep small extensions self-contained. For large schemas, list every callable
  # and let the caller select its complete input and output definitions.
  if overview and len(types) > 6000:
    return (
      f'Use help("{name}", "function_name") for the types of one function '
      f'or help("{name}", "*") for all types.\n\n{signatures}'
    )
  return "\n".join(
    ["from typing import Any, Literal, NotRequired, TypedDict", types, "", signatures]
  )
