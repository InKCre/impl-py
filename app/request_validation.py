"""Report schema diagnostics without exporting request data or validator messages."""

from typing import get_args

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic_core import ErrorType

from inkcre_core.libs.obsrv.telemetry import emit_event


def _location(request: Request, parts: tuple) -> str:
  # Locations can contain arbitrary dictionary keys, union tags and unknown fields.
  # Walk only declared model fields and array indices. Never echo the unknown key.
  source = parts[0] if parts else None
  if source != "body":
    return source if source in ("query", "path", "cookie", "header") else "request"
  field = getattr(request.scope.get("route"), "body_field", None)
  schema = getattr(getattr(field, "field_info", None), "annotation", None)
  path = "body"
  for name in parts[1:13]:
    args = [item for item in get_args(schema) if item is not type(None)]
    if isinstance(name, int):
      path += "[]"
      schema = args[0] if args else None
      continue
    if len(args) == 1:
      schema = args[0]
    if not isinstance(schema, type) or not issubclass(schema, BaseModel):
      return path + ".*"
    child = schema.model_fields.get(name)
    if child is None:
      return path + ".*"
    path += "." + name
    schema = child.annotation
  return path


async def validation_failure(request: Request, exc: RequestValidationError) -> JSONResponse:
  errors = exc.errors()
  first = errors[0] if errors else {}
  code = first.get("type")
  route = request.scope.get("route")
  emit_event(
    "http.validation_failed",
    {
      "http.route": getattr(route, "path", "unknown"),
      "http.response.status_code": 422,
      "error.type": code if code in get_args(ErrorType) else "other",
      "reason": _location(request, first.get("loc", ())),
      "inkcre.validation.count": len(errors),
    },
  )
  return await request_validation_exception_handler(request, exc)
