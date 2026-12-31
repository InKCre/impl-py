import argparse
import json
from pathlib import Path
import sys
from functools import partial
from urllib import error, parse, request
import uuid


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from inkcre_core.auth import create_peer_jwt


PROBE_PEER_ID = uuid.UUID("00000000-0000-4000-8000-000000000099")
PROBE_EXTENSION_NAME = "inkcre/postgrest-contract-probe"


def _call(
  base_url: str,
  path: str,
  *,
  method: str = "GET",
  token: str | None = None,
  document: object | None = None,
) -> tuple[int, bytes]:
  headers = {"Accept": "application/json"}
  if token is not None:
    headers["Authorization"] = f"Bearer {token}"
  body = None
  if document is not None:
    headers["Content-Type"] = "application/json"
    headers["Prefer"] = "return=representation"
    body = json.dumps(document).encode()
  http_request = request.Request(
    f"{base_url.rstrip('/')}/{path.lstrip('/')}",
    data=body,
    headers=headers,
    method=method,
  )
  try:
    with request.urlopen(http_request, timeout=10) as response:
      return response.status, response.read()
  except error.HTTPError as exc:
    return exc.code, exc.read()


def verify(base_url: str, secret: str, wrong_secret: str) -> dict[str, object]:
  """Prove representative read/write and rejection semantics."""
  call = partial(_call, base_url, token=create_peer_jwt(secret, lifetime_seconds=600))
  invalid_token = create_peer_jwt(wrong_secret, lifetime_seconds=600)
  peer_id = str(PROBE_PEER_ID)
  peer = f"peers?id=eq.{parse.quote(peer_id, safe='')}"
  peers = "peers?select=id&limit=1"
  extension = f"extensions?name=eq.{parse.quote(PROBE_EXTENSION_NAME, safe='')}"
  patch = partial(call, extension, method="PATCH")
  checks: dict[str, int] = {}

  def check(
    key: str, expected: int, response: tuple[int, bytes], label: str | None = None
  ) -> bytes:
    status, payload = response
    if status != expected:
      name = label or key.replace("_", " ")
      raise RuntimeError(f"{name} returned HTTP {status}, expected {expected}")
    checks[key] = status
    return payload

  call(peer, method="DELETE")
  check("authenticated_read", 200, call(peers))
  record = {
    "id": peer_id,
    "name": "postgrest-contract-probe",
    "labels": ["contract-probe"],
    "config": {},
    "config_schema": {},
  }
  created = json.loads(
    check("authenticated_write", 201, call("peers", method="POST", document=record))
  )
  if not created or created[0].get("id") != peer_id:
    raise RuntimeError("authenticated write returned an unexpected record")

  call(extension, method="DELETE")
  new_extension = {"name": PROBE_EXTENSION_NAME, "config": {}}
  check(
    "extension_insert",
    201,
    call("extensions", method="POST", document=new_extension),
    "Extension insert",
  )
  check("shared_config_update", 200, patch(document={"config": {"probe": True}}))
  check("shared_state_update", 200, patch(document={"state": {"shared": True}}))
  state = json.loads(check("shared_state_read", 200, call(f"{extension}&select=state")))
  if not state or state[0].get("state") != {"shared": True}:
    raise RuntimeError("shared state read returned an unexpected value")
  check(
    "non_object_state_rejected",
    400,
    patch(document={"state": []}),
    "non-object state update",
  )
  check(
    "identity_update_denied",
    403,
    patch(document={"name": "inkcre/renamed-probe"}),
    "Extension identity update",
  )
  check(
    "anonymous_state_write_denied",
    401,
    patch(token=None, document={"state": {"unauthorized": True}}),
    "anonymous state write",
  )
  status, _ = patch(document={"version": "2.0.0"})
  if status not in (400, 403):
    raise RuntimeError(f"legacy Extension version field was not rejected: HTTP {status}")
  checks["removed_legacy_selection_fields"] = status

  installation = {
    "distribution": "python",
    "version": "1.0.0",
    "source_repository": None,
    "config_schema": None,
    "enabled": True,
  }
  target = {"p_name": PROBE_EXTENSION_NAME, "p_peer_id": peer_id}

  def install(**fields: object) -> tuple[int, bytes]:
    return call(
      "rpc/patch_extension_installation", method="POST", document={**target, **fields}
    )

  inserted = check(
    "installation_insert", 200, install(p_patch=installation), "Peer installation insert"
  )
  if json.loads(inserted) != installation:
    raise RuntimeError("installation insert returned an unexpected value")
  stale = check(
    "stale_installation_patch_rejected",
    200,
    install(p_patch={"enabled": False}, p_expected={"version": "2.0.0"}),
    "stale installation patch",
  )
  if json.loads(stale) is not None:
    raise RuntimeError("stale installation patch unexpectedly changed the entry")
  check(
    "installation_map_update_denied",
    403,
    patch(document={"installations": {}}),
    "whole installation map update",
  )
  saved = check(
    "installation_read",
    200,
    call(f"{extension}&select=installations"),
    "Peer installation read",
  )
  if json.loads(saved) != [{"installations": {peer_id: installation}}]:
    raise RuntimeError("shared Extension row returned unexpected installations")
  check(
    "legacy_enabled_rpc_removed",
    404,
    call(
      "rpc/set_extension_peer_enabled",
      method="POST",
      document={**target, "p_enabled": True},
    ),
    "removed enabled RPC",
  )
  check(
    "legacy_participation_table_removed",
    404,
    call("extension_peer_participations?limit=1"),
    "removed participation table",
  )
  removed = check(
    "installation_cleanup",
    200,
    install(p_patch=None, p_expected={}),
    "Peer installation cleanup",
  )
  if json.loads(removed) != installation:
    raise RuntimeError("installation cleanup returned an unexpected value")
  check("extension_cleanup", 204, call(extension, method="DELETE"), "Extension cleanup")

  check("wrong_secret", 401, call(peers, token=invalid_token))
  check("anonymous", 401, call(peers, token=None), "anonymous request")
  check("cleanup", 204, call(peer, method="DELETE"), "probe cleanup")
  return {"status": "ok", "surface": "postgrest", "checks": checks}


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser()
  parser.add_argument("--base-url", required=True)
  parser.add_argument("--jwt-secret", required=True)
  parser.add_argument("--wrong-jwt-secret", required=True)
  return parser


def main() -> int:
  args = build_parser().parse_args()
  try:
    result = verify(
      args.base_url,
      args.jwt_secret,
      args.wrong_jwt_secret,
    )
  except Exception:
    print(
      json.dumps(
        {
          "status": "error",
          "surface": "postgrest",
          "reason": "acceptance_failed",
        },
        sort_keys=True,
      )
    )
    return 1
  print(json.dumps(result, sort_keys=True))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
