from app.database_contract.readiness import (
  ContractReadiness,
  ReadinessProbe,
  check_database_contract,
  get_repository_heads,
)


DatabaseReadiness = ContractReadiness


def check_database_readiness(
  database_url: str | None = None,
  *,
  timeout_seconds: float | None = None,
) -> ContractReadiness:
  """Check the runtime profile without importing lifecycle mutations."""
  return check_database_contract(
    profile="runtime",
    database_url=database_url,
    timeout_seconds=timeout_seconds,
  )


__all__ = [
  "ContractReadiness",
  "DatabaseReadiness",
  "ReadinessProbe",
  "check_database_readiness",
  "get_repository_heads",
]
