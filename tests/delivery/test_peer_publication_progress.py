from email.message import Message
import io
import json
from unittest.mock import MagicMock
from urllib.error import HTTPError
from uuid import UUID

import pytest

from scripts import configure_peer_runtime


BASE = "https://preview.invalid"


@pytest.mark.parametrize(
  ("mode", "expect_time"),
  [("advances", 160), ("stalls", 90), ("fails", 7), ("total", 120)],
)
def test_peer_publication_uses_startup_progress(monkeypatch, mode, expect_time):
  partial = configure_peer_runtime.expected_capability_snapshot(BASE)[:-1]
  published = configure_peer_runtime.expected_capability_snapshot(BASE)
  peer_id = UUID(int=1)
  now = 0
  cursor = MagicMock()
  connection = MagicMock()
  connection.cursor.return_value.__enter__.return_value = cursor
  opened = MagicMock()
  opened.__enter__.return_value = connection
  monkeypatch.setattr(
    configure_peer_runtime, "database_connection", lambda database_url: opened
  )

  def row():
    query = cursor.execute.call_args.args[0]
    if "SELECT config" in query:
      return ({},)
    return (published if mode == "advances" and now >= 160 else partial, True)

  cursor.fetchone.side_effect = row

  def http(url, *, timeout):
    assert url == BASE + "/readyz"
    provisioning = now // 70 if mode in {"advances", "total"} and now < 120 else 0
    completed = 1 if mode == "advances" and now >= 140 else 0
    failed = mode == "fails" and now >= 7
    runtime = {
      "phase": "failed" if failed else "starting",
      "step": "extension_environment" if provisioning else "extensions",
      "provisioning_completed": provisioning,
      "extensions_completed": completed,
    }
    body = io.BytesIO(json.dumps({"runtime": runtime}).encode())
    raise HTTPError(url, 503, "Not ready", Message(), body)

  def sleep(seconds):
    nonlocal now
    now += seconds
    assert now <= expect_time

  monkeypatch.setattr(configure_peer_runtime.urllib.request, "urlopen", http)
  monkeypatch.setattr(configure_peer_runtime.time, "sleep", sleep)
  monkeypatch.setattr(configure_peer_runtime.time, "monotonic", lambda: now)

  def configure():
    configure_peer_runtime.configure_peer_runtime(
      "unused-database-url",
      peer_id,
      BASE,
      wait_seconds=90,
      total_wait_seconds=120 if mode == "total" else 300,
    )

  if mode == "advances":
    configure()
  elif mode == "total":
    with pytest.raises(RuntimeError, match="exceeded the total startup timeout"):
      configure()
  elif mode == "stalls":
    with pytest.raises(RuntimeError, match="exact live capability publication stalled"):
      configure()
  else:
    with pytest.raises(RuntimeError, match=r"phase failed \(step extensions\)"):
      configure()
  assert now == expect_time
