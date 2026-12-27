import io
from email.message import Message
import json
import secrets
import sys
from urllib.error import HTTPError

import pytest

from deploy.integrations.chatgpt import heroku
from inkcre_core.auth import decode_peer_jwt


@pytest.mark.parametrize("ready", [True, False])
def test_pending_extensions_checks_exact_enabled_runtime(monkeypatch, ready):
  secret = secrets.token_hex(32)
  running = {"enabled": True, "running": True, "loaded_version": "1.2.0"}
  rows = [
    {**running, "name": "inkcre/ready"},
    {**running, "name": "inkcre/stopped", "running": False},
    {**running, "name": "inkcre/stale", "loaded_version": "1.1.0"},
    {**running, "name": "inkcre/cycling", "restart_required": True},
    {**running, "name": "inkcre/disabled", "enabled": False, "running": False},
  ]

  def respond(request, timeout):
    assert request.full_url == "https://preview.invalid/extension-management/v2"
    assert json.loads(request.data) == {"action": "status"}
    decode_peer_jwt(request.headers["Authorization"].removeprefix("Bearer "), secret)
    status = {
      "extensions": [{"version": "1.2.0", "restart_required": False, **r} for r in rows]
    }
    body = io.BytesIO(json.dumps(status).encode())
    if not ready:
      raise HTTPError(request.full_url, 503, "Not ready", Message(), body)
    return body

  monkeypatch.setattr(heroku.urllib.request, "urlopen", respond)
  runtime_ready, pending, _ = heroku.extension_status("https://preview.invalid", secret)
  assert runtime_ready is ready
  assert pending == [
    "inkcre/stopped@1.2.0",
    "inkcre/stale@1.2.0",
    "inkcre/cycling@1.2.0",
  ]


@pytest.fixture
def verify(monkeypatch):
  """Run the real startup loop with a controlled deployment and clock."""
  responses = {
    "/config-vars": {"JWT_SECRET": "test", "INKCRE_MCP_SINK_ID": "sink"},
    "": {"web_url": "https://preview.invalid"},
  }
  dyno = {
    "type": "web",
    "state": "up",
    "release": {"version": 7},
    "command": "python /opt/inkcre-chatgpt/launcher.py",
  }
  now = 0

  def run(*args: str, available_at: int = 0, limit: int = 0, size: str = "basic"):
    dyno["size"] = size

    def api(app, path):
      if path == "/dynos":
        return [dyno] if now >= available_at else []
      return responses[path]

    def sleep(seconds):
      nonlocal now
      now += seconds
      assert now <= limit

    monkeypatch.setattr(sys, "argv", ["verify", "verify", "--app", "preview", *args])
    monkeypatch.setattr(heroku, "api", api)
    monkeypatch.setattr(heroku.time, "sleep", sleep)
    heroku.main()

  monkeypatch.setattr(heroku, "validate_config", lambda config: None)
  monkeypatch.setattr(heroku, "VERIFY_IDLE_SECONDS", 9)
  monkeypatch.setattr(heroku.time, "monotonic", lambda: now)
  monkeypatch.setattr(heroku, "sink_ready", lambda base, config: True)
  monkeypatch.setattr(heroku, "tunnel_ready", lambda app, dyno: True)
  return run


@pytest.mark.parametrize("restores", [True, False])
def test_verify_waits_and_reports_pending(monkeypatch, verify, restores):
  polls = []
  sink_probes = []

  def pending(base, secret):
    now = heroku.time.monotonic()
    polls.append(now)
    return (
      (True, [], {"phase": "ready"})
      if restores and now >= 6
      else (False, ["inkcre/stopped@1.2.0"], {})
    )

  def sink_ready(base, config):
    sink_probes.append(heroku.time.monotonic())
    return True

  monkeypatch.setattr(heroku, "extension_status", pending)
  monkeypatch.setattr(heroku, "sink_ready", sink_ready)

  def run():
    verify("--release", "7", available_at=3, limit=9)

  if restores:
    run()
    assert sink_probes == [6]
  else:
    with pytest.raises(
      SystemExit, match="Extension recovery stalled; still pending: inkcre/stopped@1.2.0"
    ):
      run()
    assert not sink_probes
  assert polls == [3, 6]


@pytest.mark.parametrize("report_extensions", [False, True])
def test_verify_stops_on_failed_runtime_without_waiting(
  monkeypatch, verify, report_extensions
):
  status: dict[str, object] = {
    "runtime": {"phase": "failed", "step": "extension_environment"}
  }
  if report_extensions:
    status["extensions"] = [
      {"name": "inkcre/broken", "version": "1.2.0", "enabled": True, "error": "private"},
      {"name": "inkcre/pending", "version": "2.0.0", "enabled": True},
    ]

  def respond(request, timeout):
    body = io.BytesIO(json.dumps(status).encode())
    raise HTTPError(request.full_url, 503, "Not ready", Message(), body)

  monkeypatch.setattr(heroku.urllib.request, "urlopen", respond)
  with pytest.raises(SystemExit) as error:
    verify()

  failed = "inkcre/broken@1.2.0" if report_extensions else "none reported"
  assert str(error.value) == (
    f"Core runtime phase failed (step extension_environment). Failed Extensions: {failed}"
  )


@pytest.mark.parametrize("maximum", [15, 30])
def test_verify_allows_running_extensions_to_advance_past_initial_deadline(
  monkeypatch, verify, maximum
):
  def status(base, secret):
    now = heroku.time.monotonic()
    if now >= 21:
      return True, [], {"phase": "ready"}
    return (
      False,
      ["inkcre/pending@1.2.0"],
      {"phase": "starting", "step": "extensions", "extensions_completed": now // 6},
    )

  monkeypatch.setattr(heroku, "extension_status", status)

  def run():
    verify("--release", "7", "--total-wait-seconds", str(maximum), limit=21, size="eco")

  if maximum < 21:
    with pytest.raises(SystemExit, match="exceeded the total startup timeout"):
      run()
    assert heroku.time.monotonic() == maximum
  else:
    run()
    assert heroku.time.monotonic() == 21


def test_tunnel_and_deployment_check_mark_different_clients(monkeypatch):
  from deploy.integrations.chatgpt import launcher

  for key in ("INKCRE_TUNNEL_ID", "INKCRE_TUNNEL_API_KEY", "INKCRE_MCP_PAT"):
    monkeypatch.setenv(key, secrets.token_hex(16))
  monkeypatch.setenv("INKCRE_MCP_SINK_ID", "1")
  monkeypatch.setenv("PORT", "8000")

  def supervise(core, tunnel, env, *args):
    for option, client in (
      ("extra-headers", "tunnel"),
      ("discovery-extra-headers", "tunnel_discovery"),
    ):
      assert f"--mcp.{option}=X-InKCre-MCP-Client: {client}" in tunnel
      assert f"--mcp.{option}=Authorization: env:INKCRE_MCP_AUTHORIZATION" in tunnel
    assert env["INKCRE_MCP_AUTHORIZATION"] not in str(tunnel)
    return 0

  def respond(request, timeout):
    assert request.get_header("X-inkcre-mcp-client") == "deployment_check"
    return io.BytesIO(b'{"result":{"capabilities":{"tools":{}}}}')

  monkeypatch.setattr(launcher, "supervise", supervise)
  assert launcher.main() == 0
  monkeypatch.setattr(heroku.urllib.request, "urlopen", respond)
  assert heroku.sink_ready(
    "https://preview.invalid",
    {"INKCRE_MCP_SINK_ID": "1", "INKCRE_MCP_PAT": secrets.token_hex(16)},
  )
