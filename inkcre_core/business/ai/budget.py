"""Price a physical dispatch in integer billionths of the tariff currency."""

from uuid import uuid4

from inkcre_core.persistence.ai.uow import ai_uow
from inkcre_core.schemas.ai.cost import Reservation, TokenTariff


class AIQuotaExceeded(RuntimeError):
  """No money was reserved. Do not send or retry automatically."""


async def reserve(
  tariff: TokenTariff, purpose: str, count: int, *, provider: int | None = None
) -> Reservation:
  if tariff.provider_monthly_nano is not None and provider is None:
    raise ValueError("Missing provider for scoped budget")
  if tariff.monthly_nano is None and tariff.provider_monthly_nano is None:
    raise ValueError("Missing AI provider or account budget")
  if min(count, tariff.max_tokens_per_input, tariff.token_nano) < 1:
    raise ValueError("Unpriced AI operation")
  attempt = uuid4()
  ceiling = (
    max(tariff.token_nano, tariff.visual_token_nano) * count * tariff.max_tokens_per_input
  )
  reservation = Reservation(attempt, tariff, ceiling, provider)
  async with ai_uow() as repository:
    allowed = await repository.reserve_cost(reservation, purpose)
  if not allowed:
    raise AIQuotaExceeded("AI budget exhausted or suspended")
  return reservation


async def release(reservation: Reservation) -> None:
  """Return a declined request's hold once. Unknown outcomes stay reserved."""
  async with ai_uow() as repository:
    await repository.release_cost(reservation.attempt)


async def settle(
  reservation: Reservation, input_tokens: int, visual_tokens: int = 0
) -> None:
  if type(input_tokens) is not int or input_tokens <= 0:
    raise ValueError("Missing AI usage receipt")
  if type(visual_tokens) is not int or visual_tokens < 0:
    raise ValueError("Invalid visual usage receipt")
  amount = reservation.tariff.input_cost(input_tokens, visual_tokens)
  async with ai_uow() as repository:
    recorded = await repository.settle_cost(
      reservation.attempt, input_tokens, amount, visual_tokens
    )
  if not recorded:
    raise RuntimeError("Unknown or already settled AI reservation")
  # Commit the overrun before raising. Future reservations fail closed.
  if amount > reservation.ceiling:
    raise RuntimeError("AI price bound violated, further dispatch suspended")
