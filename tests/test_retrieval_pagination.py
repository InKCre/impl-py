"""Public retrieval routes must pass positions back to the Peer that issued them."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi.testclient import TestClient
import pytest

from inkcre_core.auth import create_peer_jwt
from inkcre_core.business.lexical_retrieval import LEXICAL_RETRIEVAL_CAPABILITY
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.semantic_retrieval import (
  SEMANTIC_RETRIEVAL_CAPABILITY,
  SemanticRetrievalManager,
)
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.lexical_retrieval import (
  LexicalRetrievalRequest,
  LexicalTargetsRequest,
)
from inkcre_core.schemas.pagination import InvalidCursor
from inkcre_core.schemas.semantic_retrieval import (
  SemanticRetrievalRequest,
  VectorRetrievalOptions,
)
from inkcre_core.utils.pagination import keyset_page
from run import api_app, settings


LOCAL = UUID(int=1)
REMOTE = UUID(int=2)


@pytest.fixture
def client(monkeypatch):
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  monkeypatch.setattr(PeerManager, "get_current_peer_ref", lambda: LOCAL)
  return TestClient(
    api_app, headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  )


@pytest.mark.parametrize("feature", ["lexical", "semantic"])
def test_cursor_round_trip_belongs_to_executing_peer(client, monkeypatch, feature):
  cursor = "opaque-to-the-gateway"
  body: dict[str, object] = {"matches": []}
  if feature == "semantic":
    body["profile"] = 1
  delegate = AsyncMock(
    side_effect=[
      {"status": 200, "body": {**body, "next_cursor": cursor}},
      {"status": 200, "body": body},
      {"status": 422, "body": {"detail": "private provider text"}},
    ]
  )
  monkeypatch.setattr(PeerManager, "delegate", delegate)
  path = f"/retrieval/{feature}?route_to_peer={REMOTE}"
  first = client.post(path, json={"query": "needle"})
  assert first.status_code == 200
  second = client.post(
    path, json={"query": "needle", "cursor": first.json()["next_cursor"]}
  )
  assert second.status_code == 200
  assert second.json()["next_cursor"] is None
  call = delegate.await_args
  assert call is not None
  assert call.args[0] == (
    LEXICAL_RETRIEVAL_CAPABILITY if feature == "lexical" else SEMANTIC_RETRIEVAL_CAPABILITY
  )
  assert call.args[1]["body"]["cursor"] == cursor
  assert call.kwargs == {"route_to_peer": REMOTE}

  rejected = client.post(path, json={"query": "changed", "cursor": cursor})
  assert rejected.status_code == 422
  assert "private provider text" not in rejected.text
  assert (
    client.post(path, json={"query": "needle", "cursor": "x" * 2049}).status_code == 422
  )
  assert delegate.await_count == 3


@pytest.mark.parametrize(
  "path",
  [
    "/lexical-retrieval",
    "/lexical-retrieval/targets",
    "/semantic-retrieval",
    "/retrieval/lexical",
    "/retrieval/semantic",
    f"/retrieval/lexical?route_to_peer={LOCAL}",
    f"/retrieval/semantic?route_to_peer={LOCAL}",
  ],
)
def test_local_rejection_precedes_retrieval(client, monkeypatch, path):
  delegate = AsyncMock()
  embed = AsyncMock()
  monkeypatch.setattr(PeerManager, "delegate", delegate)
  monkeypatch.setattr(SemanticRetrievalManager, "prepare_query", embed)
  response = client.post(path, json={"query": "needle", "cursor": "foreign"})
  assert response.status_code == 422
  assert "Invalid or stale cursor" in response.text
  delegate.assert_not_awaited()
  embed.assert_not_awaited()


@pytest.mark.parametrize(
  "result",
  [{"status": 200}, {"status": 200, "body": {}}, {"status": 503}, {"unexpected": 1}],
)
@pytest.mark.parametrize("feature", ["lexical", "semantic"])
def test_bad_peer_response_is_never_an_empty_page(client, monkeypatch, feature, result):
  delegate = AsyncMock(return_value=result)
  monkeypatch.setattr(PeerManager, "delegate", delegate)
  response = client.post(
    f"/retrieval/{feature}?route_to_peer={REMOTE}", json={"query": "needle"}
  )
  assert response.status_code == 502
  delegate.assert_awaited_once()


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_lookahead_counts_targets_not_evidence(count):
  request = LexicalTargetsRequest(query="needle", limit=2)
  rows = [owner for owner in range(count) for _ in range(owner + 2)]
  groups, cursor = request.window.grouped_page(rows, key=lambda owner: owner)
  assert groups == [[owner] * (owner + 2) for owner in range(min(count, 2))]
  assert request.window.fetch_size == 3
  if count <= 2:
    assert cursor is None
  else:
    assert cursor is not None
    second = LexicalTargetsRequest(query=request.query, cursor=cursor, limit=1)
    assert second.window.offset == 2
    assert second.window.page([2]) == ([2], None)


@pytest.mark.parametrize(
  "model, params, resized",
  [
    (LexicalRetrievalRequest, {"limit": 3}, {"limit": 5}),
    (LexicalTargetsRequest, {"limit": 3, "evidence_for": 4}, {"limit": 5}),
    (
      SemanticRetrievalRequest,
      {"options": {"limit": 3}},
      {"options": {"limit": 5, "entity_types": ["relation", "block"]}},
    ),
    (
      FeatureQuery,
      {"limit": 3, "features": ["lexical", "semantic"]},
      {"limit": 5, "matches_limit": 12},
    ),
  ],
)
def test_shortened_page_continues_at_first_undelivered_rank(model, params, resized):
  query = {"query": "needle", **params}
  window = model.model_validate(query).window
  page, cursor = window.page([0, 1, 2, 3])
  assert page == [0, 1, 2] and cursor
  # A smaller transport budget delivers only the first two entries.
  continued = {**query, **resized, "cursor": window.cursor_after(2)}
  second = model.model_validate(continued).window
  assert (second.offset, second.limit) == (2, 5)
  assert second.page([2, 3]) == ([2, 3], None)
  with pytest.raises(ValueError, match="Invalid or stale cursor"):
    _ = model.model_validate({**continued, "query": "changed"}).window


def test_evidence_cursor_requires_same_owner():
  first = LexicalTargetsRequest(query="needle", evidence_for=3)
  second = LexicalTargetsRequest(
    query="needle", evidence_for=4, cursor=first.window.cursor_after(1)
  )
  with pytest.raises(InvalidCursor):
    _ = second.window


@pytest.mark.parametrize(
  "model, options, resize",
  [
    (LexicalRetrievalRequest, {}, {"limit": 5}),
    (LexicalTargetsRequest, {"evidence_for": 7}, {"limit": 5}),
    (SemanticRetrievalRequest, {}, {"options": VectorRetrievalOptions(limit=5)}),
    (FeatureQuery, {"features": ["semantic"]}, {"limit": 5}),
  ],
)
def test_copying_a_used_request_resolves_its_new_page(model, options, resize):
  original = model.model_validate({"query": "needle", **options})
  after = original.window.cursor_after(20)
  continued = original.model_copy(update={"cursor": after, **resize})
  assert (continued.window.offset, continued.window.limit) == (20, 5)
  assert original.window.offset == 0
  with pytest.raises(InvalidCursor):
    _ = continued.model_copy(update={"query": "different"}).window


@pytest.mark.parametrize("limit", [None, 2, 3, 4])
def test_keyset_boundary_uses_original_order_and_the_last_included_key(limit):
  rows = [("same", 1), ("same", 0), ("earlier", 7)]
  page, cursor = keyset_page(rows, limit, key=lambda row: row[1])
  assert page == rows[:limit]
  assert cursor == (0 if limit == 2 else None)
  assert len(rows) == 3
