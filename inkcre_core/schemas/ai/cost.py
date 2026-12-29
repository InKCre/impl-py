from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class TokenTariff:
  account: str
  version: str
  token_nano: int
  max_tokens_per_input: int
  monthly_nano: int | None
  trial_nano: int | None = None
  provider_monthly_nano: int | None = None

  currency: str = "USD"
  visual_token_nano: int = 0

  def input_cost(self, tokens: int, visual_tokens: int = 0) -> int:
    """Quote and settle with the same immutable price snapshot."""
    return self.token_nano * tokens + self.visual_token_nano * visual_tokens


@dataclass(frozen=True)
class Reservation:
  attempt: UUID
  tariff: TokenTariff
  ceiling: int
  provider: int | None = None
