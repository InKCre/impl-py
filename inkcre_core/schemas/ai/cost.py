from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class TokenTariff:
  account: str
  version: str
  token_nusd: int
  max_tokens_per_input: int
  monthly_nusd: int
  trial_nusd: int | None = None


@dataclass(frozen=True)
class Reservation:
  attempt: UUID
  tariff: TokenTariff
  ceiling: int
