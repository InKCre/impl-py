from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import datetime
import json
import random
import typing

import pydantic

from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.peer import (
  PEER_HTTP_PROTOCOL,
  CapabilityID,
  CorePeerConfig,
  PeerCapabilityAdvertisement,
  PeerModel,
  PeerRef,
  normalize_capability_snapshot,
)
from inkcre_core.context import current_core

from .contracts import (
  CapabilityDelegationUnavailable,
  DuplicatePeerRegistrationError,
  PeerInbound,
  PeerOutboundFactory,
  PeerProtocolConfigurationError,
  PeerRequestNotExecuted,
)
from .http import PeerHTTPOutbound
from inkcre_core.persistence.peer.repository import PeerRepository
from inkcre_core.persistence.peer.uow import peer_statement, peer_uow


logger = DiagnosticLogger(__name__)


@dataclass(frozen=True)
class _Candidate:
  peer: PeerModel
  advertisement: PeerCapabilityAdvertisement


@dataclass(frozen=True)
class _ConfirmedPublication:
  peer_id: PeerRef
  fingerprint: bytes
  capabilities_json: str


def _validate_config(raw: dict[str, JSONValue]) -> CorePeerConfig:
  try:
    return CorePeerConfig.model_validate(raw)
  except pydantic.ValidationError as error:
    raise ValueError("Current Peer config is invalid") from error


class PeerManager:
  """Own Peer facts, local inbound registry, discovery, and one-shot routing."""

  _random: random.Random = random.SystemRandom()

  @classmethod
  async def register_self(cls) -> PeerModel:
    """Upsert runtime-owned identity/schema without changing owner configuration."""
    options = current_core().options
    schema = CorePeerConfig.model_json_schema()
    async with peer_uow() as peers:
      peer = await peers.register(
        options.peer_id, options.peer_name, options.application_version, schema
      )
    logger.info("Peer registered", extra={"peer": str(peer.id), "peer_name": peer.name})
    return peer

  @classmethod
  def get_current_peer_ref(cls) -> PeerRef:
    return current_core().options.peer_id

  @classmethod
  async def get_current_config_async(cls) -> CorePeerConfig:
    async with peer_statement() as peers:
      config = await peers.require_config(cls.get_current_peer_ref())
    return _validate_config(config)

  @classmethod
  async def get_async(cls, peer: PeerRef) -> PeerModel | None:
    async with peer_statement() as peers:
      return await peers.get(peer)

  @classmethod
  async def get_all(cls) -> tuple[PeerModel, ...]:
    async with peer_statement() as peers:
      return await peers.get_all()

  @classmethod
  async def get_with_lease(cls, peer: PeerRef) -> dict[str, typing.Any] | None:
    async with peer_statement() as peers:
      rows, _ = await peers.with_leases(peer_id=peer)
    return rows[0] if rows else None

  @classmethod
  async def list_with_leases(
    cls, *, limit: int | None = None, cursor: PeerRef | None = None
  ) -> tuple[list[dict[str, typing.Any]], PeerRef | None]:
    async with peer_statement() as peers:
      return await peers.with_leases(limit=limit, cursor=cursor)

  @classmethod
  def register_inbound(cls, inbound: PeerInbound) -> bool:
    """Register one inbound and report whether this call added it."""
    existing = current_core().inbounds.get(inbound.capability)
    if existing is inbound or existing == inbound:
      return False
    if existing is not None:
      raise DuplicatePeerRegistrationError(
        f"Capability inbound {inbound.capability!r} is already registered"
      )
    current_core().inbounds[inbound.capability] = inbound
    return True

  @classmethod
  def unregister_inbound(cls, capability: CapabilityID) -> None:
    current_core().inbounds.pop(capability, None)

  @classmethod
  def register_outbound(
    cls,
    protocol: str,
    factory: PeerOutboundFactory,
  ) -> None:
    existing = current_core().outbounds.get(protocol)
    if existing is factory:
      return
    if existing is not None:
      raise DuplicatePeerRegistrationError(
        f"Peer outbound {protocol!r} is already registered"
      )
    current_core().outbounds[protocol] = factory

  @classmethod
  def setup_builtin_outbounds(cls) -> None:
    cls.register_outbound(PEER_HTTP_PROTOCOL, PeerHTTPOutbound)

  @classmethod
  def _advertise(cls, raw_config: dict[str, JSONValue]) -> list[dict[str, JSONValue]]:
    config = _validate_config(raw_config)
    advertisements = normalize_capability_snapshot(
      advertisement
      for inbound in current_core().inbounds.values()
      if (advertisement := inbound.advertise(config)) is not None
    )
    return [
      typing.cast(dict[str, JSONValue], advertisement.model_dump(mode="json"))
      for advertisement in advertisements
    ]

  @classmethod
  async def publish_self(cls) -> PeerModel:
    """Replace this Peer-owned capability snapshot from current config/registry."""
    async with cls._publication() as peers:
      peer = await peers.get(cls.get_current_peer_ref())
      assert peer is not None  # Publication holds the row lock.
      return peer

  @classmethod
  async def renew_self_lease(cls, ttl_seconds: int) -> datetime.datetime:
    """Renew liveness through the database-time helper."""
    if ttl_seconds <= 0:
      raise ValueError("Peer lease TTL must be positive")
    async with peer_statement() as peers:
      return await peers.renew_lease(cls.get_current_peer_ref(), ttl_seconds)

  @classmethod
  async def refresh_self(cls, ttl_seconds: int) -> PeerModel:
    """Refresh advertisement, then renew its route lease."""
    peer = await cls.publish_self()
    peer.lease_expires_at = await cls.renew_self_lease(ttl_seconds)
    return peer

  @classmethod
  @asynccontextmanager
  async def _publication(cls) -> AsyncGenerator[PeerRepository]:
    """Compare using JSONB semantics. A failed renewal cannot confirm a snapshot."""
    core = current_core()
    peer_id = core.options.peer_id
    async with peer_uow() as peers:
      publication = await peers.lock_publication(peer_id)
      if publication is None:
        raise RuntimeError("Current Peer must be registered before publication")
      config, fingerprint = publication
      capabilities_json = json.dumps(
        cls._advertise(config), sort_keys=True, separators=(",", ":")
      )
      observed = _ConfirmedPublication(peer_id, fingerprint, capabilities_json)
      if observed != core._confirmed_peer_publication:
        updated_fingerprint = await peers.sync_capabilities(peer_id, capabilities_json)
        if updated_fingerprint is not None:
          observed = replace(observed, fingerprint=updated_fingerprint)
      yield peers
    core._confirmed_peer_publication = observed

  @classmethod
  async def maintain_self(cls, ttl_seconds: int) -> None:
    """Reconcile the published capabilities and renew the lease in one transaction."""
    async with cls._publication() as peers:
      await peers.renew_lease(cls.get_current_peer_ref(), ttl_seconds)

  @classmethod
  async def maintain_on_demand(cls, ttl_seconds: int) -> bool:
    """Retain normal renewal while another live Peer can route work to us."""
    # Publish before looking for collaborators so two waking Peers cannot both miss.
    await cls.maintain_self(ttl_seconds)
    async with peer_statement() as peers:
      return await peers.has_other_lease(current_core().options.peer_id)

  @classmethod
  async def clear_self_lease(cls) -> None:
    async with peer_statement() as peers:
      await peers.clear_lease(current_core().options.peer_id)

  @classmethod
  async def delegate(
    cls,
    capability: CapabilityID,
    payload: JSONValue,
    *,
    route_to_peer: PeerRef | None = None,
  ) -> JSONValue:
    """Execute through one eligible Peer, failing over only after non-execution."""
    candidates = await cls._candidates(capability, route_to_peer)
    attempted = 0
    for candidate in candidates:
      factory = current_core().outbounds.get(candidate.advertisement.inbound.protocol)
      if factory is None:
        continue
      try:
        outbound = factory(
          candidate.peer,
          candidate.advertisement.inbound.parameters,
        )
      except PeerProtocolConfigurationError:
        continue
      attempted += 1
      try:
        return await outbound.execute(payload)
      except PeerRequestNotExecuted:
        if route_to_peer is not None:
          break
        continue
    raise CapabilityDelegationUnavailable(
      f"No eligible Peer completed capability {capability!r}; attempted={attempted}"
    )

  @classmethod
  async def _candidates(
    cls,
    capability: CapabilityID,
    route_to_peer: PeerRef | None,
  ) -> tuple[_Candidate, ...]:
    async with peer_statement() as peers_repository:
      peers = await peers_repository.candidates(
        current_core().options.peer_id, route_to_peer
      )

    candidates: list[_Candidate] = []
    for peer in peers:
      try:
        snapshots = peer.capability_snapshot()
      except (pydantic.ValidationError, ValueError):
        logger.warning(
          "Skipping malformed Peer capability snapshot",
          extra={"peer": str(peer.id)},
        )
        continue
      for advertisement in snapshots:
        if (
          advertisement.id == capability
          and advertisement.inbound.protocol in current_core().outbounds
        ):
          candidates.append(_Candidate(peer, advertisement))
          break

    if route_to_peer is None:
      cls._random.shuffle(candidates)
    return tuple(candidates)
