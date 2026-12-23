from datetime import datetime
from functools import partial
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.routes import organization, retrieval
from app.business.peer.routes import peer_capability, peer_inbounds
from inkcre_core import current_core
from inkcre_core.business.lexical_retrieval import (
  LexicalRetrievalManager,
  LexicalRetrievalDelegationError,
)
from inkcre_core.business.organization import (
  MediaInterpretationBehaviorResolver,
  OrganizationAgentNotFoundError,
  OrganizationBlockNotFoundError,
  OrganizationNotConfiguredError,
  RuminationBehaviorResolver,
)
from inkcre_core.business.peer import PeerHTTPOutbound, PeerManager, PeerOutcomeUnknown
from inkcre_core.business.peer.main import _Candidate
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SemanticRetrievalDelegationError,
  SemanticRetrievalManager,
  SemanticRetrievalNotConfiguredError,
)
from inkcre_core.schemas.peer import PEER_HTTP_PROTOCOL, CorePeerConfig, PeerModel
from inkcre_core.schemas.semantic_retrieval import SemanticRetrievalResult


def test_peer_capability_follows_only_its_mounted_route():
  router = APIRouter(prefix="/tools")

  @router.get("/ping", include_in_schema=False)
  @peer_capability("test.ping")
  async def ping() -> str:
    return "pong"

  @router.post("/local")
  async def local() -> None:
    pass

  app = FastAPI()
  assert not list(peer_inbounds(app.routes))
  app.include_router(router, prefix="/v2")
  (inbound,) = peer_inbounds(app.routes)
  ad = inbound.advertise(CorePeerConfig(http_public_base_url="http://peer.test"))
  assert ad is not None and ad.id == "test.ping"
  assert ad.inbound.parameters == {"method": "GET", "url": "http://peer.test/v2/tools/ping"}
  assert TestClient(app).request(inbound.method, inbound.path).json() == "pong"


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

  monkeypatch.setattr(PeerManager, "_candidates", candidates)
  monkeypatch.setitem(current_core().outbounds, PEER_HTTP_PROTOCOL, PeerHTTPOutbound)
  transport = httpx.ASGITransport(app=client.app, raise_app_exceptions=False)
  monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
  return peer.id


@pytest.mark.parametrize(
  "failure",
  [(EmbeddingProfileNotFoundError, 404), (SemanticRetrievalNotConfiguredError, 409)],
)
def test_semantic_failure_survives_round_trip(
  client, remote, monkeypatch, async_runner, failure
):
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
    async_runner.run(SemanticRetrievalManager.retrieve("probe", route_to_peer=remote))


def test_only_peer_v1_serializes_legacy_relation_names(
  client, remote, monkeypatch, async_runner
):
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
  sdk = async_runner.run(SemanticRetrievalManager.retrieve("probe", route_to_peer=remote))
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
  "operation",
  [
    (RuminationBehaviorResolver, "ruminate"),
    (MediaInterpretationBehaviorResolver, "interpret"),
  ],
)
@pytest.mark.parametrize(
  "error",
  [
    OrganizationBlockNotFoundError,
    OrganizationNotConfiguredError,
    OrganizationAgentNotFoundError,
  ],
)
def test_organization_failure_survives_round_trip(
  monkeypatch, async_runner, remote, operation, error
):
  owner, method = operation
  local = AsyncMock(side_effect=error("unavailable"))
  monkeypatch.setattr(owner, f"{method}_local", local)
  with pytest.raises(error, match="unavailable"):
    async_runner.run(getattr(owner, method)(12, route_to_peer=remote))
  local.assert_awaited_once()


@pytest.mark.parametrize("kind", ["lexical", "semantic"])
def test_unavailable_and_unknown_are_distinct(client, monkeypatch, kind):
  target = {"route_to_peer": str(uuid4())}
  path = f"/retrieval/{kind}"
  monkeypatch.setattr(PeerManager, "_candidates", AsyncMock(return_value=()))
  assert client.post(path, json={"query": "probe"}, params=target).status_code == 503
  dispatch = AsyncMock(side_effect=PeerOutcomeUnknown("timeout"))
  monkeypatch.setattr(PeerManager, "delegate", dispatch)
  assert client.post(path, json={"query": "probe"}, params=target).status_code == 502
  dispatch.assert_awaited_once()


def test_unrelated_404_is_not_a_missing_profile(monkeypatch, async_runner):
  response = {"status": 404, "body": {"detail": "Not Found"}}
  monkeypatch.setattr(PeerManager, "delegate", AsyncMock(return_value=response))
  with pytest.raises(SemanticRetrievalDelegationError):
    async_runner.run(SemanticRetrievalManager.retrieve("probe", route_to_peer=uuid4()))


def test_lexical_result_restores_block_types(monkeypatch, async_runner):
  block: dict[str, object] = {
    "id": 1,
    "resolver": "core.text.v1",
    "content": "x",
    "created_at": "2026-01-01T00:00:00Z",
  }
  match = {"block": block, "label": "x", "excerpt": "x", "evidence": "terms", "rank": 1}
  dispatch = AsyncMock(return_value={"status": 200, "body": {"matches": [match]}})
  monkeypatch.setattr(PeerManager, "delegate", dispatch)
  result = async_runner.run(LexicalRetrievalManager.retrieve("x", route_to_peer=uuid4()))
  assert isinstance(result.matches[0].block.created_at, datetime)
  block["id"] = "bad-id"
  with pytest.raises(LexicalRetrievalDelegationError):
    async_runner.run(LexicalRetrievalManager.retrieve("x", route_to_peer=uuid4()))
