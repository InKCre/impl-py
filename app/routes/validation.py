import contextlib

import fastapi.exceptions
import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import psycopg.errors
from sqlalchemy.exc import IntegrityError

from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import AIRateLimited
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SemanticRetrievalNotConfiguredError,
)
from inkcre_core.business.retrieval_delegation import RetrievalDelegationError
from inkcre_core.schemas.pagination import InvalidCursor


@contextlib.contextmanager
def database_write():
  """Translate database-owned reference/invariant conflicts for an explicit write.

  Do not pre-read referenced rows or repeat CHECK predicates in the adapter.
  This is not a global database-error handler: connection faults, programming
  errors and generated-key collisions still propagate as server failures.
  """
  try:
    yield
  except IntegrityError as error:
    if not isinstance(
      error.orig, (psycopg.errors.ForeignKeyViolation, psycopg.errors.CheckViolation)
    ):
      raise
    detail = {"message": error.orig.diag.message_primary}
    if error.orig.diag.constraint_name:
      detail["constraint"] = error.orig.diag.constraint_name
    raise fastapi.exceptions.HTTPException(409, detail) from error


@contextlib.contextmanager
def request_input(*path: str | int, strip: tuple[str | int, ...] = ()):
  """Map only the enclosed input operation, never Resolver execution/output."""

  def location(parts):
    parts = tuple(parts)
    if strip and parts[: len(strip)] == strip:
      parts = parts[len(strip) :]
    return ("body", *path, *parts)

  try:
    yield
  except pydantic.ValidationError as error:
    details = [
      {**item, "loc": location(item["loc"])} for item in error.errors(include_url=False)
    ]
    raise fastapi.exceptions.RequestValidationError(details) from error
  except jsonschema.ValidationError as error:
    raise fastapi.exceptions.RequestValidationError(
      [
        {
          "loc": location(error.absolute_path),
          "msg": error.message,
          "type": "json_schema",
          "input": error.instance,
        }
      ]
    ) from error


@contextlib.contextmanager
def ranked_retrieval():
  """Translate errors at the executing Peer, including when routers are mounted alone."""
  try:
    yield
  except SemanticRetrievalNotConfiguredError as error:
    raise fastapi.exceptions.HTTPException(409, str(error)) from error
  except EmbeddingProfileNotFoundError as error:
    raise fastapi.exceptions.HTTPException(404, str(error)) from error
  except AIQuotaExceeded as error:
    raise fastapi.exceptions.HTTPException(429, "AI budget unavailable") from error
  except AIRateLimited as error:
    raise fastapi.exceptions.HTTPException(
      429, str(error), headers={"Retry-After": str(error.retry_after)}
    ) from error
  except InvalidCursor as error:
    raise fastapi.exceptions.RequestValidationError(
      [{"loc": ("body", "cursor"), "msg": str(error), "type": "value_error"}]
    ) from error
  except RetrievalDelegationError as error:
    # Preserve input rejections without forwarding a Peer's private diagnostics.
    raise fastapi.exceptions.HTTPException(
      422 if error.status == 422 else 502, str(error)
    ) from error
