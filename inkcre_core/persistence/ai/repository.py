from uuid import UUID

from sqlalchemy import select, text
from sqlmodel import col

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.ai.cost import Reservation
from inkcre_core.schemas.ai import AIModelModel, AIProviderModel


class AIRepository(Repository):
  async def execution_records(
    self, model_id: int
  ) -> tuple[AIModelModel | None, AIProviderModel | None]:
    statement = (
      select(AIModelModel, AIProviderModel)
      .outerjoin(AIProviderModel, col(AIModelModel.provider) == col(AIProviderModel.id))
      .where(col(AIModelModel.id) == model_id)
    )
    row = (await self._session.execute(statement)).one_or_none()
    return (row[0], row[1]) if row is not None else (None, None)

  async def get_model(self, model_id: int) -> AIModelModel | None:
    return await self._session.get(AIModelModel, model_id)

  async def get_provider(self, provider_id: int) -> AIProviderModel | None:
    return await self._session.get(AIProviderModel, provider_id)

  async def list_models(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[AIModelModel], int | None]:
    return await self._page(AIModelModel, lambda row: row.id, limit, cursor)

  async def reserve_cost(self, reservation: Reservation, purpose: str) -> bool:
    tariff = reservation.tariff
    # Acquire in its own statement: READ COMMITTED must take a new snapshot
    # after a concurrent reservation commits. Never hold the lock over I/O.
    await self._session.execute(
      text("SELECT pg_advisory_xact_lock(189721, hashtext(:account))"),
      {"account": tariff.account},
    )
    statement = text("""
      WITH clock AS (
        SELECT date_trunc('month', statement_timestamp() AT TIME ZONE 'UTC')::date AS month
      ), usage AS (
        SELECT coalesce(sum(coalesce(settled_nano, reserved_nano)) FILTER (
                 WHERE period = clock.month OR settled_nano IS NULL
               ), 0) AS monthly_cost,
               coalesce(sum(coalesce(settled_nano, reserved_nano)) FILTER (
                 WHERE provider = :provider
                   AND (period = clock.month OR settled_nano IS NULL)
               ), 0) AS provider_cost,
               coalesce(sum(coalesce(settled_nano, reserved_nano)), 0) AS trial_cost,
               bool_or(settled_nano > reserved_nano) AS breached
        FROM inkcre_internal.ai_cost_reservations CROSS JOIN clock
        WHERE currency = :currency AND account = :account AND released_at IS NULL
      )
      INSERT INTO inkcre_internal.ai_cost_reservations
        (attempt, account, period, tariff, purpose, reserved_nano, provider, currency)
      SELECT :attempt, :account, clock.month, :tariff, :purpose,
             :ceiling, :provider, :currency
      FROM usage CROSS JOIN clock
      WHERE breached IS NOT TRUE
        AND (CAST(:monthly AS bigint) IS NULL OR monthly_cost + :ceiling <= :monthly)
        AND (CAST(:provider_limit AS bigint) IS NULL
             OR provider_cost + :ceiling <= :provider_limit)
        AND (CAST(:trial AS bigint) IS NULL OR trial_cost + :ceiling <= :trial)
      RETURNING attempt
    """)
    result = await self._session.execute(
      statement,
      {
        "attempt": reservation.attempt,
        "account": tariff.account,
        "currency": tariff.currency,
        "tariff": tariff.version,
        "purpose": purpose,
        "ceiling": reservation.ceiling,
        "monthly": tariff.monthly_nano,
        "provider": reservation.provider,
        "provider_limit": tariff.provider_monthly_nano,
        "trial": tariff.trial_nano,
      },
    )
    return result.scalar_one_or_none() is not None

  async def release_cost(self, attempt: UUID) -> None:
    await self._session.execute(
      text("""
      UPDATE inkcre_internal.ai_cost_reservations SET released_at = statement_timestamp()
      WHERE attempt = :attempt AND settled_nano IS NULL AND released_at IS NULL
    """),
      {"attempt": attempt},
    )

  async def settle_cost(
    self, attempt: UUID, tokens: int, amount: int, visual_tokens: int = 0
  ) -> bool:
    # Pending amounts carry forward. A call settling after midnight UTC
    # still counts against the new month, with created_at retaining its start.
    result = await self._session.execute(
      text("""
      UPDATE inkcre_internal.ai_cost_reservations
      SET input_tokens = :tokens, visual_tokens = :visual, settled_nano = :amount,
          period = greatest(
            period, date_trunc('month', statement_timestamp() AT TIME ZONE 'UTC')::date
          )
      WHERE attempt = :attempt AND settled_nano IS NULL AND released_at IS NULL
      RETURNING attempt
    """),
      {"attempt": attempt, "tokens": tokens, "amount": amount, "visual": visual_tokens},
    )
    return result.scalar_one_or_none() is not None
