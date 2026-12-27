from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import typing
import uuid
import urllib.error
import urllib.request

from psycopg.types.json import Jsonb


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.database_contract.connection import database_connection
from inkcre_core.schemas.peer import CorePeerConfig, PEER_HTTP_PROTOCOL
from scripts.startup_progress import DEFAULT_TOTAL_WAIT_SECONDS, StartupProgress


DEVELOPMENT_CAPABILITIES = {
  "core.extension.management.v2": "/extension-management/v2",
  "core.organization.rumination.v1": "/organization/ruminate",
  "core.semantic_retrieval.v1": "/semantic-retrieval",
}
CAPABILITY_PATHS = {
  **DEVELOPMENT_CAPABILITIES,
  "core.feature_retrieval.lexical.v1": "/lexical-retrieval",
}


def expected_capability_snapshot(
  base_url: str, paths: dict[str, str] = CAPABILITY_PATHS
) -> list[dict[str, typing.Any]]:
  config = CorePeerConfig(http_public_base_url=base_url)
  normalized = config.http_public_base_url
  if normalized is None:  # pragma: no cover - non-null caller invariant
    raise ValueError("deployed Peer HTTP base URL is required")
  return [
    {
      "id": capability,
      "inbound": {
        "protocol": PEER_HTTP_PROTOCOL,
        "parameters": {
          "method": "POST",
          "url": f"{normalized}{path}",
        },
      },
    }
    for capability, path in sorted(paths.items())
  ]


def published_capabilities(values: object) -> dict[str, dict[str, object]] | None:
  if not isinstance(values, list):
    return None
  return {
    row["id"]: row
    for row in values
    if isinstance(row, dict) and isinstance(row.get("id"), str)
  }


def snapshot_is_ready(
  capabilities: object,
  lease_is_live: bool,
  expected: list[dict[str, typing.Any]],
) -> bool:
  published = published_capabilities(capabilities)
  return (
    lease_is_live
    and published is not None
    and all(published.get(item["id"]) == item for item in expected)
  )


def read_runtime(base_url: str) -> dict[str, object]:
  """Read startup milestones from the public, read-only readiness endpoint."""
  try:
    try:
      response = urllib.request.urlopen(base_url + "/readyz", timeout=3)
    except urllib.error.HTTPError as error:
      response = error
    with response:
      if response.code not in (200, 503):
        return {}
      payload = json.load(response)
    runtime = payload.get("runtime") if isinstance(payload, dict) else None
    return runtime if isinstance(runtime, dict) else {}
  except (OSError, ValueError):
    return {}


def observe_runtime(base_url: str, progress: StartupProgress) -> None:
  runtime = read_runtime(base_url)
  if runtime.get("phase") == "failed":
    raise RuntimeError(
      f"Core runtime phase failed (step {runtime.get('step') or 'unknown'})"
    )
  progress.observe(runtime)
  require_wait_budget(progress)


def require_wait_budget(progress: StartupProgress) -> None:
  if progress.total_expired:
    raise RuntimeError("Peer capability publication exceeded the total startup timeout")


def configure_peer_runtime(
  database_url: str,
  peer_id: uuid.UUID,
  http_public_base_url: str,
  *,
  wait_seconds: float,
  total_wait_seconds: float = DEFAULT_TOTAL_WAIT_SECONDS,
) -> None:
  expected = expected_capability_snapshot(http_public_base_url)
  normalized_url = typing.cast(
    str,
    CorePeerConfig(http_public_base_url=http_public_base_url).http_public_base_url,
  )
  progress = StartupProgress(wait_seconds, total_wait_seconds)
  with database_connection(database_url) as connection:
    while True:
      require_wait_budget(progress)
      with connection.cursor() as cursor:
        cursor.execute(
          "SELECT config FROM inkcre.peers WHERE id = %s FOR UPDATE",
          (peer_id,),
        )
        row = cursor.fetchone()
        if row is not None:
          current = CorePeerConfig.model_validate(row[0] or {})
          next_config = current.model_copy(
            update={"http_public_base_url": normalized_url}
          ).model_dump(mode="json")
          cursor.execute(
            "UPDATE inkcre.peers SET config = %s WHERE id = %s",
            (Jsonb(next_config), peer_id),
          )
          break
      connection.rollback()
      observe_runtime(normalized_url, progress)
      if progress.stalled:
        raise RuntimeError(f"Peer {peer_id} registration stalled")
      time.sleep(1)
    connection.commit()
    progress.observe({"phase": "peer_configured"})

    while True:
      observe_runtime(normalized_url, progress)
      with connection.cursor() as cursor:
        cursor.execute(
          "SELECT capabilities, "
          "lease_expires_at > statement_timestamp() "
          "FROM inkcre.peers WHERE id = %s",
          (peer_id,),
        )
        row = cursor.fetchone()
      require_wait_budget(progress)
      if row is None:
        raise RuntimeError(f"Peer {peer_id} disappeared during convergence")
      if snapshot_is_ready(row[0], bool(row[1]), expected):
        return
      connection.rollback()
      if progress.stalled:
        raise RuntimeError(f"Peer {peer_id} exact live capability publication stalled")
      time.sleep(1)


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser()
  parser.add_argument("--peer-id", type=uuid.UUID, required=True)
  parser.add_argument("--http-public-base-url", required=True)
  parser.add_argument(
    "--wait-seconds", type=float, default=90, help="Maximum time without startup progress"
  )
  parser.add_argument(
    "--total-wait-seconds",
    type=int,
    default=DEFAULT_TOTAL_WAIT_SECONDS,
    help="Maximum total startup wait",
  )
  return parser


def main() -> int:
  args = build_parser().parse_args()
  database_url = os.getenv("DATABASE_URL", "")
  if not database_url:
    raise SystemExit("DATABASE_URL is required")
  if args.wait_seconds < 0 or args.total_wait_seconds <= 0:
    raise SystemExit("The idle wait must be non-negative and the total wait positive")
  configure_peer_runtime(
    database_url,
    args.peer_id,
    args.http_public_base_url,
    wait_seconds=args.wait_seconds,
    total_wait_seconds=args.total_wait_seconds,
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
