"""HTTP capabilities advertised by the Core and its Extensions."""

from collections.abc import Callable, Iterator, Sequence

from fastapi.routing import iter_route_contexts
from starlette.routing import BaseRoute

from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.schemas.peer import CapabilityID


_CAPABILITY = "__inkcre_peer_capability__"


def peer_capability[F: Callable[..., object]](
  capability: CapabilityID,
  *additional: CapabilityID,
) -> Callable[[F], F]:
  """Mark an HTTP endpoint for publication without registering it at import time."""

  def mark(endpoint: F) -> F:
    setattr(endpoint, _CAPABILITY, (capability, *additional))
    return endpoint

  return mark


def peer_inbounds(routes: Sequence[BaseRoute]) -> Iterator[PeerHTTPInbound]:
  """Use the mounted path, including prefixes from enclosing routers."""
  for route in iter_route_contexts(routes):
    capabilities: tuple[CapabilityID, ...] = getattr(route.endpoint, _CAPABILITY, ())
    if not capabilities:
      continue
    if not route.path or "{" in route.path or not route.methods or len(route.methods) != 1:
      raise ValueError(f"Peer capability {capabilities[0]!r} requires one fixed HTTP route")
    for capability in capabilities:
      yield PeerHTTPInbound(capability, next(iter(route.methods)), route.path)
