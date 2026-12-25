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
  runtime_ready, pending = heroku.extension_status("https://preview.invalid", secret)
  assert runtime_ready is ready
  assert pending == [
    "inkcre/stopped@1.2.0",
    "inkcre/stale@1.2.0",
    "inkcre/cycling@1.2.0",
  ]


@pytest.mark.parametrize("restores", [True, False])
def test_verify_waits_and_reports_pending(monkeypatch, restores):
  monkeypatch.setattr(
    sys, "argv", ["verify", "verify", "--app", "preview", "--release", "7"]
  )
  monkeypatch.setattr(heroku, "validate_config", lambda config: None)
  dyno = {
    "type": "web",
    "state": "up",
    "release": {"version": 7},
    "command": "python /opt/inkcre-chatgpt/launcher.py",
    "size": "basic",
  }
  responses = {
    "/config-vars": {"JWT_SECRET": "test", "INKCRE_MCP_SINK_ID": "sink"},
    "": {"web_url": "https://preview.invalid"},
  }
  now = 0
  polls = []
  sink_probes = []

  def api(app, path):
    if path == "/dynos":
      return [dyno] if now >= 3 else []
    return responses[path]

  def sleep(seconds):
    nonlocal now
    now += seconds

  def pending(base, secret):
    polls.append(now)
    return (True, []) if restores and now >= 6 else (False, ["inkcre/stopped@1.2.0"])

  def sink_ready(base, config):
    sink_probes.append(now)
    return True

  monkeypatch.setattr(heroku, "api", api)
  monkeypatch.setattr(heroku, "VERIFY_SECONDS", 9)
  monkeypatch.setattr(heroku.time, "monotonic", lambda: now)
  monkeypatch.setattr(heroku.time, "sleep", sleep)
  monkeypatch.setattr(heroku, "extension_status", pending)
  monkeypatch.setattr(heroku, "sink_ready", sink_ready)
  monkeypatch.setattr(heroku, "tunnel_ready", lambda app, dyno: True)
  if restores:
    heroku.main()
    assert sink_probes == [6]
  else:
    with pytest.raises(
      SystemExit, match="Enabled Extensions still pending: inkcre/stopped@1.2.0"
    ):
      heroku.main()
    assert not sink_probes
  assert polls == [3, 6]
