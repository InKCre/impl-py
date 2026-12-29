"""Local-only SMTP submission tests; never connect a real SMTP account."""

from email.parser import BytesParser
from email.policy import default
from pathlib import Path
import smtplib
import sys

import pytest

from extensions.mail import submit


EML = (
  b"From: local@example.test\r\n"
  b"To: friend@example.test\r\n"
  b"Cc: copy@example.test, friend@example.test\r\n"
  b"Bcc: private@example.test\r\n"
  b"Subject: Reviewed\r\n"
  b"Message-ID: <single-draft@example.test>\r\n\r\nBody\r\n"
)


class FakeSMTP:
  def __init__(self, *, refused: str | None = None, interrupted: bool = False):
    self.refused = refused
    self.interrupted = interrupted
    self.calls = []

  def login(self, username, password):
    assert username == "account@example.test"
    assert password == "fake-credential"  # noqa: S105 - simulated credentials
    self.calls.append(("login",))

  def mail(self, sender):
    self.calls.append(("mail", sender))
    return 250, b"OK"

  def rcpt(self, recipient):
    self.calls.append(("rcpt", recipient))
    return (550 if recipient == self.refused else 250), b"OK"

  def data(self, wire):
    self.calls.append(("data", wire))
    if self.interrupted:
      raise smtplib.SMTPServerDisconnected("simulated lost response")
    return 250, b"OK"

  def close(self):
    self.calls.append(("close",))


def send(message):
  submit.submit(
    message, "smtp.example.test", 465, False, "account@example.test", "fake-credential"
  )


@pytest.fixture
def local_home(monkeypatch, tmp_path):
  monkeypatch.setattr(Path, "home", lambda: tmp_path)
  return tmp_path


def test_envelope_and_exactly_one_data(monkeypatch, local_home):
  message = submit.read_message(EML)
  client = FakeSMTP()
  connections = []

  def connect(*args):
    connections.append(args)
    return client

  monkeypatch.setattr(submit, "_connect", connect)
  send(message)
  assert connections == [("smtp.example.test", 465, False)]
  assert client.calls[:5] == [
    ("login",),
    ("mail", "local@example.test"),
    ("rcpt", "friend@example.test"),
    ("rcpt", "copy@example.test"),
    ("rcpt", "private@example.test"),
  ]
  wire = BytesParser(policy=default).parsebytes(client.calls[5][1])
  assert wire["Bcc"] is None
  assert wire["To"].addresses[0].addr_spec == "friend@example.test"
  assert wire.get_content() == "Body\r\n"
  assert client.calls[-1] == ("close",)
  marker = submit._submission_marker(message.message_id)
  assert marker.exists() and not marker.read_bytes()
  assert marker.is_relative_to(local_home)
  with pytest.raises(submit.SubmissionError, match="already has"):
    send(message)
  assert len(connections) == 1


def test_refused_rcpt_aborts_before_data(monkeypatch, local_home):
  client = FakeSMTP(refused="copy@example.test")
  monkeypatch.setattr(submit, "_connect", lambda *args: client)
  message = submit.read_message(EML)
  with pytest.raises(submit.SubmissionError, match="rejected a recipient"):
    send(message)
  assert not any(call[0] == "data" for call in client.calls)
  assert not submit._submission_marker(message.message_id).exists()


def test_unknown_data_result_blocks_retry(monkeypatch, local_home):
  client = FakeSMTP(interrupted=True)
  monkeypatch.setattr(submit, "_connect", lambda *args: client)
  message = submit.read_message(EML)
  with pytest.raises(submit.SubmissionError, match="unconfirmed"):
    send(message)
  assert submit._submission_marker(message.message_id).exists()
  with pytest.raises(submit.SubmissionError, match="already has"):
    send(message)
  assert sum(call[0] == "data" for call in client.calls) == 1


@pytest.mark.parametrize(
  "bad",
  [
    b"To: wrong@example.test\r\n" + EML,
    EML.replace(b"friend@example.test", b"bad@"),
    b"Resent-To: wrong@example.test\r\n" + EML,
    EML.replace(b"From: local@example.test", b"From: a@x,b@x"),
    EML.replace(b"Message-ID: <single-draft@example.test>\r\n", b""),
  ],
)
def test_rejects_ambiguous_envelope_or_identity(bad):
  with pytest.raises(submit.SubmissionError):
    submit.read_message(bad)


def test_local_cli_requires_confirmation(monkeypatch, local_home, capsys):
  path = local_home / "message.eml"
  path.write_bytes(EML)
  monkeypatch.setattr(
    sys,
    "argv",
    [
      "submit.py",
      str(path),
      "--host",
      "smtp.example.test",
      "--username",
      "account@example.test",
    ],
  )
  monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
  monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
  monkeypatch.setattr("builtins.input", lambda _: "no")
  monkeypatch.setattr(
    submit, "_connect", lambda *args: pytest.fail("unexpected SMTP connection")
  )
  monkeypatch.setattr(
    submit, "getpass", lambda _: pytest.fail("unexpected password prompt")
  )
  assert submit.main() == 1
  output = capsys.readouterr().out
  assert "friend@example.test" in output and "private@example.test" in output
  client = FakeSMTP()
  monkeypatch.setattr("builtins.input", lambda _: "SEND")
  monkeypatch.setattr(submit, "getpass", lambda _: "fake-credential")
  monkeypatch.setattr(submit, "_connect", lambda *args: client)
  assert submit.main() == 0
  assert sum(call[0] == "data" for call in client.calls) == 1
