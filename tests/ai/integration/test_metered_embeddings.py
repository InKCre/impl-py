import datetime as dt
import json
from dataclasses import replace
from uuid import uuid4

import httpx
import pydantic
import pytest
import sqlalchemy as sa

from inkcre_core.business.ai import (
  AIManager,
  AIInputUnavailableError,
  AIOutputContractError,
)
from inkcre_core.business.ai.contracts import EmbeddingPurpose
from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.dialects import heroku
from inkcre_core.schemas.ai import AIModelModel, AIProviderModel, EmbeddingCapability
from tests.database import TestSession

pytestmark = pytest.mark.database


def _request(inputs, *, purpose: EmbeddingPurpose = "document"):
  provider = AIProviderModel(
    id=11, name="test", dialect="core.heroku-inference.v1", config={}
  )
  model = AIModelModel(
    id=12,
    provider=11,
    native_model_id=heroku.MODEL,
    capabilities=(
      EmbeddingCapability(input_modalities=["text"], output_modalities=["vector"]),
    ),
  )
  return AIManager.embed(12, inputs, 1024, purpose=purpose, records=(model, provider))


def _trial():
  return heroku.heroku_embedding_trial(
    key=pydantic.SecretStr("secret-test-value"),
    expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1),
    documents=["repo A", "repo B"],
    queries=["查找"],
  )


def test_prepaid_exact_scope_and_no_resend(async_runner, monkeypatch):
  tariff = replace(heroku._TARIFF, account=uuid4().hex, trial_nusd=102400)
  monkeypatch.setattr(heroku, "_TARIFF", tariff)

  def ledger():
    with TestSession() as db:
      return (
        db.connection()
        .execute(
          sa.text("""
        SELECT purpose, reserved_nusd, settled_nusd
        FROM inkcre_internal.ai_cost_reservations
        WHERE account = :account ORDER BY created_at
      """),
          {"account": tariff.account},
        )
        .all()
      )

  sent = []

  async def send(_client, request, **options):
    assert request.url == "https://us.inference.heroku.com/v1/embeddings"
    assert not _client.follow_redirects
    body = json.loads(request.content)
    sent.append(body["input_type"])
    assert ledger()[-1][2] is None
    if body["input_type"] == "search_query":
      raise httpx.ReadTimeout("uncertain")
    assert body["input"] == ["repo A", "repo B"]
    return httpx.Response(
      200,
      json={
        "model": heroku.MODEL,
        "data": [{"index": i, "embedding": [i + 1.0] * 1024} for i in [1, 0]],
        "usage": {"prompt_tokens": 10, "total_tokens": 10},
      },
    )

  monkeypatch.setattr(httpx.AsyncClient, "send", send)

  async def scenario():

    with pytest.raises(AIInputUnavailableError):
      await _request(["repo A"])
    with _trial():
      for items in (["repo A", "private"], ["查找"], ["repo B", "repo B"]):
        with pytest.raises(AIInputUnavailableError):
          await _request(items)
      assert not ledger()
      vectors = await _request(["repo A", "repo B"])
      assert [v[0] for v in vectors] == [1, 2]
      with pytest.raises(httpx.ReadTimeout):
        await _request(["查找"], purpose="query")
      with pytest.raises(AIInputUnavailableError):
        await _request(["查找"], purpose="query")
    with _trial(), pytest.raises(AIQuotaExceeded):
      await _request(["repo A"])
    assert sent == ["search_document", "search_query"]
    assert ledger() == [("document", 102400, 1000), ("query", 51200, None)]

  async_runner.run(scenario())


def test_invalid_receipt_does_not_release_money_or_log_body(async_runner, monkeypatch):
  tariff = replace(heroku._TARIFF, account=uuid4().hex, monthly_nusd=51200)
  monkeypatch.setattr(heroku, "_TARIFF", tariff)

  async def send(*args, **kwargs):
    return httpx.Response(200, json={"error": "private input"})

  monkeypatch.setattr(httpx.AsyncClient, "send", send)

  async def scenario():

    with _trial():
      with pytest.raises(AIOutputContractError) as exc:
        await _request(["repo A"])
      assert "private input" not in str(exc.value)
      with pytest.raises(AIQuotaExceeded):
        await _request(["repo B"])

  async_runner.run(scenario())
