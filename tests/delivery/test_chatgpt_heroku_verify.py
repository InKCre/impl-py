import io
import json
import secrets
import sys

import pytest

from deploy.integrations.chatgpt import heroku
from inkcre_core.auth import decode_peer_jwt


def test_pending_extensions_checks_exact_enabled_runtime(monkeypatch):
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
    return io.BytesIO(json.dumps(status).encode())

  monkeypatch.setattr(heroku.urllib.request, "urlopen", respond)
  assert heroku.pending_extensions("https://preview.invalid", secret) == [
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
    "/dynos": [dyno],
  }
  monkeypatch.setattr(heroku, "api", lambda app, path: responses[path])
  now = 0
  polls = []
  sink_probes = []

  def sleep(seconds):
    nonlocal now
    now += seconds

  def pending(base, secret):
    polls.append(now)
    return [] if restores and now >= 3 else ["inkcre/stopped@1.2.0"]

  def sink_ready(base, config):
    sink_probes.append(now)
    return True

  monkeypatch.setattr(heroku, "VERIFY_SECONDS", 6)
  monkeypatch.setattr(heroku.time, "monotonic", lambda: now)
  monkeypatch.setattr(heroku.time, "sleep", sleep)
  monkeypatch.setattr(heroku, "pending_extensions", pending)
  monkeypatch.setattr(heroku, "sink_ready", sink_ready)
  monkeypatch.setattr(heroku, "tunnel_ready", lambda app, dyno: True)
  if restores:
    heroku.main()
    assert sink_probes == [3]
  else:
    with pytest.raises(
      SystemExit, match="Enabled Extensions still pending: inkcre/stopped@1.2.0"
    ):
      heroku.main()
    assert not sink_probes
  assert polls == [0, 3]
