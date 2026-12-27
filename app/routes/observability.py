import asyncio

import fastapi
from pydantic import ValidationError

from app.business.peer.routes import peer_capability
from inkcre_core.libs.obsrv.backends import ObservabilityUnavailable
from inkcre_core.libs.obsrv.records import (
  ObservationPage,
  ObservationRequest,
  ObservationStatus,
)
from inkcre_core.libs.obsrv.runtime import current_observability

from .validation import bounded_body, http_error


ROUTER = fastapi.APIRouter(tags=["observability"])
_MAX_BYTES = 256 * 1024


@ROUTER.post("/observability")
@peer_capability("core.observability.v1")
async def observability(
  request: fastapi.Request,
) -> ObservationPage | ObservationStatus | dict[str, int]:
  runtime = current_observability()
  if runtime is None:
    raise fastapi.HTTPException(503, "Observability is not initialized")
  if runtime.requests_in_flight >= 4:
    raise fastapi.HTTPException(429, "Observability request capacity reached")
  runtime.requests_in_flight += 1
  try:
    async with asyncio.timeout(15):
      payload = await bounded_body(
        request, _MAX_BYTES, "Observability request exceeds 256 KiB"
      )
      with http_error(422, ValidationError, detail="Invalid observability request"):
        body = ObservationRequest.model_validate_json(payload)
      if body.expected_backend is not None and body.expected_backend != runtime.selected:
        raise fastapi.HTTPException(409, "Observability backend selection changed")
      if body.action == "status":
        return runtime.status()
      if body.action == "query":
        assert body.query is not None
        cursor = body.query.cursor
        if cursor is not None and cursor.backend != runtime.selected:
          raise fastapi.HTTPException(409, "Observability backend selection changed")
        with http_error(
          503,
          ObservabilityUnavailable,
          detail="Selected observability backend is unavailable",
        ):
          return await runtime.query(body.query)
      assert body.records is not None
      if not runtime.status().recording:
        raise fastapi.HTTPException(503, "Selected observability backend is not recording")
      accepted = sum(runtime.emit(record) for record in body.records)
      return {"accepted": accepted, "dropped": len(body.records) - accepted}
  except TimeoutError as error:
    raise fastapi.HTTPException(408, "Observability request timed out") from error
  finally:
    runtime.requests_in_flight -= 1
