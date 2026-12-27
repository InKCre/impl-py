"""Price a physical dispatch in integer billionths of a US dollar."""

from uuid import uuid4

from inkcre_core.persistence.ai.uow import ai_uow
from inkcre_core.schemas.ai.cost import Reservation, TokenTariff


class AIQuotaExceeded(RuntimeError):
  """No money was reserved. Do not send or retry automatically."""


async def reserve(tariff: TokenTariff, purpose: str, count: int) -> Reservation:
  if min(count, tariff.max_tokens_per_input, tariff.token_nusd) < 1:
    raise ValueError("Unpriced AI operation")
  attempt = uuid4()
  ceiling = count * tariff.max_tokens_per_input * tariff.token_nusd
  reservation = Reservation(attempt, tariff, ceiling)
  async with ai_uow() as repository:
    allowed = await repository.reserve_cost(reservation, purpose)
  if not allowed:
    raise AIQuotaExceeded("AI budget exhausted or suspended")
  return reservation


async def settle(reservation: Reservation, input_tokens: int) -> None:
  if type(input_tokens) is not int or input_tokens <= 0:
    raise ValueError("Missing AI usage receipt")
  amount = input_tokens * reservation.tariff.token_nusd
  async with ai_uow() as repository:
    recorded = await repository.settle_cost(reservation.attempt, input_tokens, amount)
  if not recorded:
    raise RuntimeError("Unknown or already settled AI reservation")
  # Commit the overrun before raising. Future reservations fail closed.
  if amount > reservation.ceiling:
    raise RuntimeError("AI price bound violated, further dispatch suspended")
