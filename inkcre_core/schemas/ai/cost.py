from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class TokenTariff:
  account: str
  version: str
  token_nusd: int
  max_tokens_per_input: int
  monthly_nusd: int | None
  trial_nusd: int | None = None
  provider_monthly_nusd: int | None = None

  def input_cost(self, tokens: int) -> int:
    """Quote and settle with the same immutable price snapshot."""
    return self.token_nusd * tokens


@dataclass(frozen=True)
class Reservation:
  attempt: UUID
  tariff: TokenTariff
  ceiling: int
  provider: int | None = None
