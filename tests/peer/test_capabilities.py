from functools import partial
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import organization, retrieval
from app.business.peer.routes import peer_inbounds
from inkcre_core import current_core
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import (
  MediaInterpretationBehaviorResolver,
  OrganizationAgentNotFoundError,
  OrganizationBlockNotFoundError,
  OrganizationNotConfiguredError,
  RuminationBehaviorResolver,
)
from inkcre_core.business.peer import PeerHTTPOutbound, PeerManager
from inkcre_core.business.peer.main import _Candidate
from inkcre_core.business.feature_retrieval import retrieve_features
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, CorePeerConfig, PeerModel
from tests.database import seed_blocks


@pytest.fixture
def client():
  app = FastAPI()
  app.include_router(retrieval.ROUTER)
  app.include_router(organization.ROUTER)
  with TestClient(app, raise_server_exceptions=False) as client:
    yield client


@pytest.fixture
def remote(client, monkeypatch):
  """Exercise both HTTP adapters, substituting only discovery and the socket."""
  peer = PeerModel(id=uuid4(), name="remote")
  config = CorePeerConfig(http_public_base_url="http://peer.test")
  inbounds = {i.capability: i for i in peer_inbounds(client.app.routes)}

  async def candidates(capability, target):
    assert target == peer.id
    ad = inbounds[capability].advertise(config)
    assert ad is not None
    return (_Candidate(peer, ad),)

  lookup = AsyncMock(side_effect=candidates)
  monkeypatch.setattr(PeerManager, "_candidates", lookup)
  monkeypatch.setitem(current_core().outbounds, PEER_HTTP_PROTOCOL, PeerHTTPOutbound)
  transport = httpx.ASGITransport(app=client.app, raise_app_exceptions=False)
  monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
  yield peer.id
  lookup.assert_awaited()


@pytest.mark.parametrize(
  ("owner", "method", "error"),
  [
    (RuminationBehaviorResolver, "ruminate", OrganizationBlockNotFoundError),
    (RuminationBehaviorResolver, "ruminate", OrganizationAgentNotFoundError),
    (MediaInterpretationBehaviorResolver, "interpret", OrganizationNotConfiguredError),
  ],
)
async def test_organization_failure_survives_round_trip(
  monkeypatch, remote, owner, method, error
):
  monkeypatch.setattr(owner, f"{method}_local", AsyncMock(side_effect=error("unavailable")))
  with pytest.raises(error, match="unavailable"):
    await getattr(owner, method)(12, route_to_peer=remote)


@pytest.mark.database
async def test_delegated_features_keep_target_and_evidence(remote, empty_graph):
  register_core_resolvers()
  (source,) = seed_blocks(["reference match"])
  await LexicalRetrievalManager.maintain()
  result = await retrieve_features(
    FeatureQuery(query="reference", features=["lexical"]), route_to_peer=remote
  )
  (hit,) = result.items
  assert hit.entity == f"block:{source.id}"
  (reason,) = hit.reasons
  assert reason.kind == "feature" and reason.feature == "lexical"
  assert reason.evidence and reason.evidence.entity == hit.entity
