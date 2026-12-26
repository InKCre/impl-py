from datetime import datetime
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
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SemanticRetrievalDelegationError,
  SemanticRetrievalManager,
  SemanticRetrievalNotConfiguredError,
)
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, CorePeerConfig, PeerModel
from inkcre_core.schemas.semantic_retrieval import SemanticRetrievalResult
from tests.database import seed_block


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
  "failure",
  [(EmbeddingProfileNotFoundError, 404), (SemanticRetrievalNotConfiguredError, 409)],
)
async def test_semantic_failure_survives_round_trip(client, remote, monkeypatch, failure):
  error, status = failure
  monkeypatch.setattr(
    SemanticRetrievalManager,
    "retrieve_local",
    AsyncMock(side_effect=error("profile failure")),
  )

  target = {"route_to_peer": str(remote)}
  for path, params in [
    ("/retrieval/semantic", {}),
    ("/semantic-retrieval", {"route_to_peer": str(uuid4())}),
    ("/retrieval/semantic", target),
  ]:
    response = client.post(path, json={"query": "probe"}, params=params)
    assert response.status_code == status
    assert response.json() == {"detail": "profile failure"}
  with pytest.raises(error, match="profile failure"):
    await SemanticRetrievalManager.retrieve("probe", route_to_peer=remote)


async def test_only_peer_v1_serializes_legacy_relation_names(client, remote, monkeypatch):
  entity = {
    "id": 3,
    "from_": 1,
    "to_": 2,
    "content": "cites",
    "updated_at": "2026-01-01T00:00:00Z",
  }
  result = SemanticRetrievalResult.model_validate(
    {"profile": 1, "matches": [{"type": "relation", "entity": entity, "score": 0.5}]}
  )
  monkeypatch.setattr(
    SemanticRetrievalManager, "retrieve_local", AsyncMock(return_value=result)
  )
  sdk = await SemanticRetrievalManager.retrieve("probe", route_to_peer=remote)
  assert isinstance(sdk.matches[0].entity.updated_at, datetime)
  body = {"query": "probe"}
  direct = client.post("/semantic-retrieval", json=body)
  assert direct.json()["matches"][0]["entity"] == entity
  local = client.post("/retrieval/semantic", json=body)
  delegated = client.post(
    "/retrieval/semantic", json=body, params={"route_to_peer": str(remote)}
  )
  assert local.json() == delegated.json()
  public = delegated.json()["matches"][0]["entity"]
  assert (public["from_block_id"], public["to_block_id"]) == (1, 2)
  assert "from_" not in public and "to_" not in public
  assert sdk.model_dump(mode="json") == local.json()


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


async def test_unrelated_404_is_not_a_missing_profile(monkeypatch):
  response = {"status": 404, "body": {"detail": "Not Found"}}
  monkeypatch.setattr(PeerManager, "delegate", AsyncMock(return_value=response))
  with pytest.raises(SemanticRetrievalDelegationError):
    await SemanticRetrievalManager.retrieve("probe", route_to_peer=uuid4())


@pytest.mark.database
async def test_lexical_result_restores_block_types(remote, empty_graph):
  register_core_resolvers()
  source = seed_block(BlockForm(resolver="core.text.v1", content="reference match"))
  await LexicalRetrievalManager.maintain()
  result = await LexicalRetrievalManager.retrieve("reference", route_to_peer=remote)
  (match,) = result.matches
  assert match.block.id == source.id
  assert match.block.created_at == source.created_at
  assert match.block.updated_at == source.updated_at
