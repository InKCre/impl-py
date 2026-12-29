import asyncio
from uuid import uuid4

import pytest

from inkcre_core.business.ai.budget import AIQuotaExceeded, reserve, settle
from inkcre_core.schemas.ai.cost import TokenTariff

pytestmark = pytest.mark.database


def test_concurrent_reservations_and_ambiguous_charges(async_runner):
  async def scenario():
    tariff = TokenTariff(uuid4().hex, "test", 1, 10, 35, 32)

    async def attempt():
      try:
        return await reserve(tariff, "document", 1)
      except AIQuotaExceeded:
        return None

    results = await asyncio.gather(*(attempt() for _ in range(12)))
    accepted = [row for row in results if row is not None]
    assert len(accepted) == 3
    await settle(accepted[0], 2)
    with pytest.raises(RuntimeError):
      await settle(accepted[0], 1)
    # Two uncertain dispatches still count. Ten units remain in the trial.
    final = await reserve(tariff, "query", 1)
    assert await attempt() is None
    with pytest.raises(RuntimeError):
      await settle(final, 11)
    with pytest.raises(AIQuotaExceeded):
      await reserve(TokenTariff(tariff.account, "other", 1, 1, 500, 500), "query", 1)

  async_runner.run(scenario())


def test_monthly_and_trial_limits_are_independent(async_runner):
  async def scenario():
    account = uuid4().hex
    await reserve(TokenTariff(account, "one", 1, 10, 10, 30), "query", 1)
    with pytest.raises(AIQuotaExceeded):
      await reserve(TokenTariff(account, "two", 1, 10, 10, 30), "document", 1)

  async_runner.run(scenario())


def test_unconfirmed_cost_survives_month_change(async_runner):
  import sqlalchemy as sa
  from tests.database import TestSession

  async def scenario():
    tariff = TokenTariff(uuid4().hex, "test", 1, 10, 10, 100)
    pending = await reserve(tariff, "query", 1)
    with TestSession() as db:
      db.connection().execute(
        sa.text("""
        UPDATE inkcre_internal.ai_cost_reservations
        SET period = period - interval '1 month'
        WHERE attempt = :attempt
      """),
        {"attempt": pending.attempt},
      )
      db.commit()
    with pytest.raises(AIQuotaExceeded):
      await reserve(tariff, "document", 1)
    await settle(pending, 1)
    with pytest.raises(AIQuotaExceeded):
      await reserve(tariff, "document", 1)

  async_runner.run(scenario())


def test_release_is_idempotent_and_exclusive_with_settlement(async_runner):
  from inkcre_core.business.ai.budget import release

  async def scenario():
    tariff = TokenTariff(uuid4().hex, "test", 1, 10, 10)
    declined = await reserve(tariff, "query", 1)
    await release(declined)
    await release(declined)
    with pytest.raises(RuntimeError):
      await settle(declined, 1)
    successful = await reserve(tariff, "document", 1)
    await settle(successful, 10)
    await release(successful)
    with pytest.raises(AIQuotaExceeded):
      await reserve(tariff, "query", 1)

  async_runner.run(scenario())
