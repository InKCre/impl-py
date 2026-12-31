"""Body-only calls made by built-in capabilities over the public JSON protocol."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import pydantic

from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.peer import CapabilityID, PeerProtocolResponse, PeerRef

from .main import PeerManager


ERROR_HEADER = "inkcre-error"


@dataclass(frozen=True)
class PeerCall:
  """One capability's JSON result and public failure contract, shared by both Peers."""

  capability: CapabilityID
  name: str
  error: type[RuntimeError]
  failures: Mapping[type[RuntimeError], tuple[int, str]] = field(default_factory=dict)
  decode_error: Callable[[PeerProtocolResponse], RuntimeError | None] | None = None

  def _rejected(self, status: int | None = None) -> RuntimeError:
    reason = f"HTTP {status}" if status is not None else "an invalid response"
    return self.error(f"{self.name} Peer returned {reason}")

  def _failure(self, response: PeerProtocolResponse) -> RuntimeError:
    if self.decode_error and (error := self.decode_error(response)):
      return error
    # A proxy or an unregistered path can also return a JSON 404.
    match response.body:
      case {"detail": str(detail)}:
        for failure, (status, code) in self.failures.items():
          if response.status == status and response.headers.get(ERROR_HEADER) == (code,):
            return failure(detail)
    return self._rejected(response.status)

  async def _response(self, peer: PeerRef, body: JSONValue) -> PeerProtocolResponse:
    raw = await PeerManager.delegate(self.capability, {"body": body}, route_to_peer=peer)
    try:
      return PeerProtocolResponse.model_validate(raw)
    except pydantic.ValidationError as exc:
      raise self._rejected() from exc

  async def result[T: pydantic.BaseModel](
    self, peer: PeerRef, body: JSONValue, model: type[T]
  ) -> T:
    response = await self._response(peer, body)
    if response.status != 200:
      raise self._failure(response)
    if "body" not in response.model_fields_set:
      raise self._rejected()
    try:
      return model.model_validate(response.body)
    except pydantic.ValidationError as exc:
      raise self._rejected() from exc

  async def empty(self, peer: PeerRef, body: JSONValue) -> None:
    response = await self._response(peer, body)
    if response.status != 204 or "body" in response.model_fields_set:
      raise self._failure(response)
