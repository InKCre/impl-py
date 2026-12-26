"""Read-only preflight and post-release checks for this Heroku integration."""

import argparse
import base64
import datetime
import hmac
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

from scripts.startup_progress import DEFAULT_TOTAL_WAIT_SECONDS, StartupProgress

from .launcher import validate_config


VERIFY_IDLE_SECONDS = 600


def api(app, path, *, body=None):
  key = os.environ.get("HEROKU_API_KEY")
  if not key:
    key = subprocess.run(
      ["heroku", "auth:token"], capture_output=True, text=True, check=True, timeout=15
    ).stdout.strip()
  request = urllib.request.Request(
    f"https://api.heroku.com/apps/{app}{path}",
    data=None if body is None else json.dumps(body).encode(),
    headers={
      "Authorization": "Bearer " + key,
      "Accept": "application/vnd.heroku+json; version=3",
      "Content-Type": "application/json",
    },
  )
  with urllib.request.urlopen(request, timeout=20) as response:
    return json.load(response)


def sink_ready(base, config):
  request = urllib.request.Request(
    base.rstrip("/") + f"/sinks/{config['INKCRE_MCP_SINK_ID']}/mcp",
    data=json.dumps(
      {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
          "protocolVersion": "2025-03-26",
          "capabilities": {},
          "clientInfo": {"name": "deployment-check", "version": "1"},
        },
      }
    ).encode(),
    headers={
      "Authorization": "Bearer " + config["INKCRE_MCP_PAT"],
      "Content-Type": "application/json",
      "Accept": "application/json, text/event-stream",
      "X-InKCre-MCP-Client": "deployment_check",
    },
  )
  with urllib.request.urlopen(request, timeout=15) as response:
    value = json.load(response)
  return "tools" in value.get("result", {}).get("capabilities", {})


def peer_token(secret):
  # The verifier also runs with a standalone Python. Match inkcre_core.auth's Peer JWT.
  def segment(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")

  now = int(time.time())
  claims = {
    "iss": "inkcre-peer",
    "aud": "inkcre-api",
    "role": "authenticated",
    "iat": now,
    "exp": now + 60,
  }
  payload = (
    segment(b'{"alg":"HS256","typ":"JWT"}') + b"." + segment(json.dumps(claims).encode())
  )
  return (
    payload + b"." + segment(hmac.digest(secret.encode(), payload, "sha256"))
  ).decode()


def extension_status(base, secret):
  request = urllib.request.Request(
    base.rstrip("/") + "/extension-management/v2",
    data=b'{"action":"status"}',
    headers={
      "Authorization": "Bearer " + peer_token(secret),
      "Content-Type": "application/json",
    },
  )
  ready = True
  try:
    with urllib.request.urlopen(request, timeout=15) as response:
      status = json.load(response)
  except urllib.error.HTTPError as error:
    if error.code != 503:
      raise
    ready = False
    with error:
      status = json.load(error)
  runtime = status.get("runtime") or {}
  if runtime.get("phase") == "failed":
    failed = [
      f"{row['name']}@{row['version']}"
      for row in status.get("extensions", [])
      if row["enabled"] and (row.get("error") or row.get("operation") == "failed")
    ]
    step = runtime.get("step") or "unknown"
    raise SystemExit(
      f"Core runtime phase failed (step {step}). "
      "Failed Extensions: " + (", ".join(failed) if failed else "none reported")
    ) from None
  if not ready and "extensions" not in status:
    return ready, None, runtime
  return (
    ready,
    [
      f"{row['name']}@{row['version']}"
      for row in status["extensions"]
      if row["enabled"]
      and (
        not row["running"]
        or row["loaded_version"] != row["version"]
        or row["restart_required"]
      )
    ],
    runtime or ({"phase": "ready"} if ready else {}),
  )


def tunnel_ready(app, dyno):
  session = api(app, "/log-sessions", body={"lines": 1500, "source": "app", "dyno": "web"})
  with urllib.request.urlopen(session["logplex_url"], timeout=20) as response:
    lines = response.read().decode().splitlines()
  started = datetime.datetime.fromisoformat(dyno["created_at"].replace("Z", "+00:00"))
  state = False
  for line in lines:
    if "[chatgpt-tunnel] Tunnel " not in line:
      continue
    try:
      timestamp = datetime.datetime.fromisoformat(line.split()[0].replace("Z", "+00:00"))
    except ValueError:
      continue
    if timestamp < started:
      continue
    if "[chatgpt-tunnel] Tunnel ready" in line:
      state = True
    elif any(
      value in line
      for value in ("Tunnel not ready", "Tunnel exited", "Tunnel client started")
    ):
      state = False
  return state


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("action", choices=("preflight", "verify"))
  parser.add_argument("--app", required=True)
  parser.add_argument("--release", type=int, help="Expected web dyno release version")
  parser.add_argument(
    "--total-wait-seconds",
    type=int,
    default=DEFAULT_TOTAL_WAIT_SECONDS,
    help="Maximum total startup wait",
  )
  args = parser.parse_args()
  if args.total_wait_seconds <= 0:
    parser.error("--total-wait-seconds must be positive")
  config = api(args.app, "/config-vars")
  validate_config(config)
  secret = config.get("JWT_SECRET")
  if not secret:
    raise SystemExit("JWT_SECRET is required to verify enabled Extensions")
  if args.action == "preflight":
    print("ChatGPT runtime configuration present; no credentials printed or changed")
    return
  base = api(args.app, "")["web_url"]
  progress = StartupProgress(VERIFY_IDLE_SECONDS, args.total_wait_seconds)
  pending = None
  runtime_ready = False
  while not progress.total_expired and not progress.stalled:
    try:
      dynos = [d for d in api(args.app, "/dynos") if d["type"] == "web"]
      if len(dynos) > 1:
        raise SystemExit("This integration expects one web dyno")
      if not dynos:
        time.sleep(3)
        continue
      dyno = dynos[0]
      if args.release is not None and dyno["release"]["version"] != args.release:
        time.sleep(3)
        continue
      if "inkcre-chatgpt/launcher.py" not in dyno["command"]:
        raise SystemExit("The web dyno is not running the ChatGPT composition")
      if dyno["state"] == "up":
        runtime_ready, current, runtime = extension_status(base, secret)
        progress.observe(runtime)
        if current is not None:
          pending = current
        if (
          runtime_ready
          and current == []
          and sink_ready(base, config)
          and tunnel_ready(args.app, dyno)
          and not progress.total_expired
        ):
          print(
            f"ChatGPT integration and enabled Extensions ready: {args.app}, "
            f"release v{dyno['release']['version']}, "
            f"Sink {config['INKCRE_MCP_SINK_ID']}, {dyno['size']}"
          )
          return
    except urllib.error.HTTPError as error:
      if error.code in {401, 403}:
        raise SystemExit(
          f"Deployment verification authorization failed (HTTP {error.code})"
        ) from None
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
      pass
    time.sleep(3)
  if progress.total_expired:
    detail = " Still pending: " + ", ".join(pending) if pending else ""
    raise SystemExit("Deployment verification exceeded the total startup timeout." + detail)
  if pending:
    raise SystemExit("Extension recovery stalled; still pending: " + ", ".join(pending))
  if pending is None:
    raise SystemExit("Could not read enabled Extension status on the expected web release")
  if not runtime_ready:
    raise SystemExit("Core runtime did not become ready on the expected web release")
  raise SystemExit("Enabled Extensions verified, but ChatGPT integration was not verified")


if __name__ == "__main__":
  main()
