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


def _request(
  inputs, *, purpose: EmbeddingPurpose = "document", managed=False, alias=11, budget=None
):
  provider = AIProviderModel(
    id=alias,
    name="test",
    dialect="core.heroku-inference.v2" if managed else "core.heroku-inference.v1",
    config={} if budget is None else {"monthly_budget_usd": budget},
  )
  model = AIModelModel(
    id=12,
    provider=alias,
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
  tariff = replace(heroku._TARIFF, account=uuid4().hex, trial_nano=102400)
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


@pytest.mark.parametrize(
  "receipt",
  [
    {"error": "private input"},
    {
      "model": "cohere.embed-english-v3",
      "data": [{"index": 0, "embedding": [1.0] * 1024}],
      "usage": {"prompt_tokens": 1, "total_tokens": 1},
    },
  ],
)
def test_invalid_receipt_does_not_release_money_or_log_body(
  async_runner, monkeypatch, receipt
):
  tariff = replace(heroku._TARIFF, account=uuid4().hex, monthly_nano=51200)
  monkeypatch.setattr(heroku, "_TARIFF", tariff)

  async def send(*args, **kwargs):
    return httpx.Response(200, json=receipt)

  monkeypatch.setattr(httpx.AsyncClient, "send", send)

  async def scenario():

    with _trial():
      with pytest.raises(AIOutputContractError) as exc:
        await _request(["repo A"])
      assert "private input" not in str(exc.value)
      with pytest.raises(AIQuotaExceeded):
        await _request(["repo B"])

  async_runner.run(scenario())


def test_managed_embedding_budget_and_batches(async_runner, monkeypatch):
  from inkcre_core.business.ai import InvalidAIProviderConfigError

  account = uuid4().hex
  monkeypatch.setattr(
    heroku, "_TARIFF", replace(heroku._TARIFF, account=account, trial_nano=1)
  )
  monkeypatch.setenv("INFERENCE_KEY", "private-deployment-key")
  monkeypatch.delenv("HEROKU_INFERENCE_MONTHLY_USD", raising=False)
  sent = []

  async def send(client, request, **kwargs):
    assert request.headers["Authorization"] == "Bearer private-deployment-key"
    body = json.loads(request.content)
    assert body["model"] == "cohere-embed-multilingual"
    inputs = body["input"]
    assert len(inputs) <= 96 and all(len(item.encode()) <= 480 for item in inputs)
    sent.append(body)
    tokens = 512 * len(inputs)
    return httpx.Response(
      200,
      json={
        "model": "cohere.embed-multilingual-v3",
        "data": [{"index": i, "embedding": [1.0] * 1024} for i in range(len(inputs))],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
      },
    )

  monkeypatch.setattr(httpx.AsyncClient, "send", send)
  with pytest.raises(InvalidAIProviderConfigError):
    async_runner.run(_request(["doc"], managed=True))
  assert not sent
  monkeypatch.setenv("HEROKU_INFERENCE_MONTHLY_USD", "0.0050688")
  values = async_runner.run(_request(["doc"] * 97, managed=True))
  assert len(values) == 97
  query = "文" * 160 + "末尾"
  assert (
    len(async_runner.run(_request([query], managed=True, alias=13, purpose="query"))) == 1
  )
  assert [len(item["input"]) for item in sent] == [96, 1, 2]
  assert sent[-1]["input_type"] == "search_query" and "".join(sent[-1]["input"]) == query
  with pytest.raises(AIQuotaExceeded):
    async_runner.run(_request(["new alias"], managed=True, alias=14))
  assert len(sent) == 3


@pytest.mark.parametrize("status", [401, 429, 502])
def test_only_explicit_declines_return_the_reservation(async_runner, monkeypatch, status):
  from inkcre_core.business.ai.contracts import AIRateLimited, AIRequestDeclined

  monkeypatch.setattr(heroku, "_TARIFF", replace(heroku._TARIFF, account=uuid4().hex))
  monkeypatch.setenv("INFERENCE_KEY", "test-key")
  monkeypatch.setenv("HEROKU_INFERENCE_MONTHLY_USD", "0.0000512")
  sent = []

  async def send(client, request, **kwargs):
    sent.append(request)
    return httpx.Response(status, headers={"Retry-After": "73"}, text="private input")

  monkeypatch.setattr(httpx.AsyncClient, "send", send)
  expected = {429: AIRateLimited, 401: AIRequestDeclined, 502: AIOutputContractError}[
    status
  ]
  with pytest.raises(expected) as exc:
    async_runner.run(_request(["private input"], managed=True))
  if isinstance(exc.value, AIRateLimited):
    assert exc.value.retry_after == 73
  assert "private input" not in str(exc.value)
  with pytest.raises(AIQuotaExceeded if status == 502 else expected):
    async_runner.run(_request(["another"], managed=True, alias=123))
  assert len(sent) == (1 if status == 502 else 2)


def test_managed_aliases_share_last_reservation_across_months(async_runner, monkeypatch):
  import asyncio

  account = uuid4().hex
  monkeypatch.setattr(heroku, "_TARIFF", replace(heroku._TARIFF, account=account))
  monkeypatch.setenv("INFERENCE_KEY", "test-key")
  monkeypatch.setenv("HEROKU_INFERENCE_MONTHLY_USD", "0.0000512")
  sent = []

  async def send(client, request, **kwargs):
    sent.append(request)
    raise httpx.ReadTimeout("unknown")

  monkeypatch.setattr(httpx.AsyncClient, "send", send)

  async def race():
    return await asyncio.gather(
      _request(["index"], managed=True),
      _request(["query"], managed=True, purpose="query", alias=22),
      return_exceptions=True,
    )

  outcomes = async_runner.run(race())
  assert {type(result) for result in outcomes} == {httpx.ReadTimeout, AIQuotaExceeded}
  assert len(sent) == 1

  with TestSession() as db:
    db.connection().execute(
      sa.text("""
        UPDATE inkcre_internal.ai_cost_reservations
        SET period=period-interval '1 month' WHERE account=:account
      """),
      {"account": account},
    )
    db.commit()
  with pytest.raises(AIQuotaExceeded):
    async_runner.run(_request(["next month"], managed=True))
  assert len(sent) == 1


def test_provider_budgets_and_shared_account_are_independent(async_runner, monkeypatch):
  account = uuid4().hex
  monkeypatch.setattr(heroku, "_TARIFF", replace(heroku._TARIFF, account=account))
  monkeypatch.setenv("INFERENCE_KEY", "test-key")
  monkeypatch.delenv("HEROKU_INFERENCE_MONTHLY_USD", raising=False)
  sent = []

  async def send(client, request, **kwargs):
    sent.append(request)
    return httpx.Response(
      200,
      json={
        "model": heroku.MODEL,
        "data": [{"index": 0, "embedding": [1.0] * 1024}],
        "usage": {"prompt_tokens": 7, "total_tokens": 7},
      },
    )

  monkeypatch.setattr(httpx.AsyncClient, "send", send)

  def charge(provider, budget):
    return async_runner.run(
      _request(["hello"], managed=True, alias=provider, budget=budget)
    )

  # A holds 512 tokens initially, settles 7 and can reserve 512 again.
  charge(21, "0.0000519")
  charge(21, "0.0000519")
  with pytest.raises(AIQuotaExceeded):
    charge(21, "0.0000519")
  charge(22, "0.0000512")
  with pytest.raises(AIQuotaExceeded):
    charge(23, 0)
  monkeypatch.setenv("HEROKU_INFERENCE_MONTHLY_USD", "0.0000532")
  with pytest.raises(AIQuotaExceeded):
    charge(24, "5")
  assert len(sent) == 3
  with TestSession() as db:
    rows = (
      db.connection()
      .execute(
        sa.text("""
      SELECT provider, sum(settled_nusd) FROM inkcre_internal.ai_cost_reservations
      WHERE account=:account GROUP BY provider ORDER BY provider
    """),
        {"account": account},
      )
      .all()
    )
    assert rows == [(21, 1400), (22, 700)]
