from collections.abc import Iterator
from copy import deepcopy
from typing import Any
from urllib.parse import unquote

import click
from jsonpointer import JsonPointer, JsonPointerException, escape

from .http import CoreRESTClient


def _references(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        if isinstance(value.get("$ref"), str):
            yield value
        for child in value.values():
            yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)


def request_schema(
    client: CoreRESTClient, path: str, method: str, *, omit: tuple[str, ...] = ()
) -> dict:
    document = client.request("GET", "/openapi.json", authenticated=False)
    definitions: dict[str, Any] = {}

    def collect(value: object) -> None:
        for item in _references(value):
            ref = item["$ref"]
            if ref.startswith("#/components/schemas/"):
                name = JsonPointer(unquote(ref[1:])).parts[2]
                if name not in definitions:
                    definitions[name] = document["components"]["schemas"][name]
                    collect(definitions[name])

    try:
        operation = document["paths"][path][method.lower()]
        schema = operation["requestBody"]["content"]["application/json"]["schema"]
        if isinstance(schema, dict) and "$ref" in schema:
            ref = schema["$ref"]
            if not ref.startswith("#/components/schemas/"):
                raise TypeError
            schema = JsonPointer(unquote(ref[1:])).resolve(document)
        if not isinstance(schema, dict):
            raise TypeError
        schema = deepcopy(schema)
        for name in omit:
            schema.get("properties", {}).pop(name, None)
        if "required" in schema:
            schema["required"] = [name for name in schema["required"] if name not in omit]
        collect(schema)
    except (KeyError, TypeError, AttributeError, RecursionError, JsonPointerException) as error:
        raise click.ClickException(
            f"当前 Core 未发布 {method.upper()} {path} 的 JSON 输入 schema；确认能力或实例已启用"
        ) from error
    if definitions:
        schema["components"] = {"schemas": definitions}
    return schema


def nested(schema: dict, field: str, child: dict) -> dict:
    """Rebase local references when putting an owner schema at its actual input position."""
    result = deepcopy(schema)
    content = deepcopy(child)
    result.setdefault("properties", {})[field] = content
    prefix = "#/properties/" + escape(field)
    for item in _references(content):
        ref = item["$ref"]
        if ref == "#" or ref.startswith("#/"):
            item["$ref"] = prefix + ref[1:]
    return result


def partial(schema: dict) -> dict:
    result = deepcopy(schema)
    result.pop("required", None)
    return result
