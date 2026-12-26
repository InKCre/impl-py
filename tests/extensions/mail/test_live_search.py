from contextlib import contextmanager
from email.header import Header
import re
import socketserver
from threading import Thread
import time
from typing import cast

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError
import pydantic
import pytest

from extensions.mail import live_search, source as mail_source
from extensions.mail.source import MailSearchInput, Source
from inkcre_core.business.source import SourceSearchError
from inkcre_core.schemas.source import SourceModel


MESSAGES = {
  1: ("12 月账单", "Bank <notice@example.test>", ""),
  2: ("December update", "Bill Service <notice@example.test>", ""),
  3: ("December update", "News <notice@example.test>", "bodytoken 账单"),
  4: ("Unrelated", "News <news@example.test>", ""),
  5: ('Exact "quote" \\ tail', "News <news@example.test>", ""),
}
USERNAME = "private-user@example.test"
TEST_SECRET = "private-test-password"  # noqa: S105 — synthetic test data
SEARCH = re.compile(rb"(CHARSET UTF-8 )?(TEXT|SUBJECT|FROM) (.+)")
QUOTED = re.compile(rb'"((?:[^"\\\r\n]|\\["\\])*)"')


class SearchServer(socketserver.ThreadingTCPServer):
  def __init__(self, mode, delays):
    super().__init__(("127.0.0.1", 0), SearchHandler)
    self.mode = mode
    self.delays = delays
    self.commands = []
    self.literals = []
    self.messages = MESSAGES


class SearchHandler(socketserver.StreamRequestHandler):
  def handle(self):
    try:
      self.exchange()
    except (BrokenPipeError, ConnectionResetError):
      pass

  def exchange(self):
    server = cast(SearchServer, self.server)
    self.wfile.write(b"* OK fake IMAP ready\r\n")
    while request := self.rfile.readline():
      tag, command = request.rstrip(b"\r\n").split(b" ", 1)
      server.commands.append(command)
      time.sleep(server.delays.get(command.split()[0], 0))
      reply = b"OK done"
      if command == b"CAPABILITY":
        self.wfile.write(b"* CAPABILITY IMAP4rev1\r\n")
      elif command.startswith(b"LOGIN "):
        if server.mode == "auth":
          reply = b"NO [AUTHENTICATIONFAILED] " + command
      elif command.startswith(b"LIST "):
        self.wfile.write(b'* LIST () "/" "INBOX"\r\n* LIST (\\Trash) "/" "Trash"\r\n')
      elif command == b'EXAMINE "INBOX"':
        if server.mode == "removed":
          reply = b"NO [NONEXISTENT] mailbox removed"
        else:
          self.wfile.write(
            b"* %d EXISTS\r\n* OK [UIDVALIDITY 42] valid\r\n" % len(server.messages)
          )
          reply = b"OK [READ-ONLY] examined"
      elif command.startswith(b"UID SEARCH "):
        reply = self.search(command.removeprefix(b"UID SEARCH "))
      elif command.startswith(b"UID FETCH "):
        self.fetch(command)
      else:
        reply = b"BAD unexpected command"
      self.wfile.write(tag + b" " + reply + b"\r\n")

  def search(self, criteria):
    server = cast(SearchServer, self.server)
    match = SEARCH.fullmatch(criteria)
    if match is None or server.mode == "unsupported":
      return b"BAD search criteria: " + criteria
    utf8, field, argument = match.groups()
    if (server.mode, field) in {("subject-only", b"FROM"), ("sender-only", b"SUBJECT")}:
      return b"BAD unsupported field"
    if literal := re.fullmatch(rb"\{([0-9]+)\}", argument):
      if server.mode == "literal-abort":
        self.wfile.write(b"* BYE literal rejected\r\n")
        return b"OK done"
      if server.mode in {"broken", "literal-early"}:
        return b"OK UID SEARCH completed"
      self.wfile.write(b"+ send literal\r\n")
      word = self.rfile.read(int(literal[1])).decode()
      assert self.rfile.read(2) == b"\r\n"
      server.literals.append(word)
    else:
      quoted = QUOTED.fullmatch(argument)
      if utf8 and (
        quoted is None
        or server.mode == "strict"
        or (server.mode in {"literal-abort", "literal-early"} and field == b"TEXT")
      ):
        return b"BAD invalid quoted string"
      if quoted is None:
        assert re.fullmatch(rb"[a-zA-Z0-9.-]+", argument)
        word = argument.decode()
      else:
        word = re.sub(rb'\\(["\\])', rb"\1", quoted[1]).decode()

    if server.mode == "broad-headers" or (
      field == b"TEXT"
      and (
        server.mode in {"broken", "subject-only", "sender-only"}
        or (
          server.mode == "shape"
          and not word.isascii()
          and len(word) == 5
          and word[2] == " "
        )
      )
    ):
      matches = list(server.messages)
    else:
      positions = {b"SUBJECT": (0,), b"FROM": (1,), b"TEXT": (0, 1, 2)}[field]
      matches = [
        number
        for number, values in server.messages.items()
        if any(word.casefold() in values[index].casefold() for index in positions)
      ]
    self.wfile.write(
      b"* SEARCH" + b"".join(b" %d" % number for number in matches) + b"\r\n"
    )
    return b"OK search"

  def fetch(self, command):
    server = cast(SearchServer, self.server)
    assert b"BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)]<0.4096>" in command
    for uid in map(int, command.split()[2].split(b",")):
      subject, sender, _body = server.messages[uid]
      headers = f"Subject: {Header(subject).encode()}\r\nFrom: {sender}\r\n\r\n".encode()
      self.wfile.write(
        b'* %d FETCH (UID %d INTERNALDATE " 1-Dec-2026 10:00:00 +0000" '
        b"BODY[HEADER.FIELDS (SUBJECT FROM)]<0> {%d}\r\n"
        % (uid, uid, len(headers))
        + headers
        + b")\r\n"
      )


@contextmanager
def imap_server(mode, delays=None):
  with SearchServer(mode, delays or {}) as server:
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
      yield server
    finally:
      server.shutdown()
      worker.join()


def search(async_runner, server, query, *, mailbox="INBOX", limit=10):
  port = server.server_address[1]
  source = SourceModel(
    id=1,
    type="mail",
    config={
      "parameters": {
        "host": "127.0.0.1",
        "port": port,
        "security": "plain",
        "username": USERNAME,
        "password": TEST_SECRET,
      },
      "excluded_mailboxes": {},
    },
  )
  return async_runner.run(
    Source(_id=1).search(source, MailSearchInput(query=query, mailbox=mailbox, limit=limit))
  )


def test_ignored_text_and_premature_literal_completion(async_runner):
  with imap_server("broken") as server:
    port = server.server_address[1]
    client = IMAPClient("127.0.0.1", port=port, ssl=False, timeout=1)
    try:
      client.login(USERNAME, TEST_SECRET)
      client.select_folder("INBOX", readonly=True)
      assert list(client.search(["TEXT", "missing"])) == list(MESSAGES)
      with pytest.raises(IMAPClientAbortError, match="waiting for continuation"):
        client.search(["SUBJECT", "账单"], charset="UTF-8")
    finally:
      client.shutdown()

    server.commands.clear()
    for query, uids in (
      ("账单", [1]),
      ("bill", [2]),
      ("不存在", []),
      ("missing", []),
      ("bodytoken", []),
    ):
      page = search(async_runner, server, query, mailbox="inbox")
      assert [hit.locator["uid"] for hit in page.hits] == uids
      assert page.coverage == "partial"
      assert page.scope == "INBOX (subject and sender only)"
    assert any(b'SUBJECT "' + "账单".encode() + b'"' in line for line in server.commands)
    assert not any(re.search(rb"\{\d+\}$", line) for line in server.commands)


def test_text_probe_matches_query_shape(async_runner):
  with imap_server("shape") as server:
    server.messages = {**MESSAGES, 6: ("每月 账单", "Bank <notice@example.test>", "")}
    page = search(async_runner, server, "每月 账单")
    assert [hit.locator["uid"] for hit in page.hits] == [6]
    assert page.scope == "INBOX (subject and sender only)"


@pytest.mark.parametrize("mode", ["literal-abort", "literal-early"])
def test_text_literal_abort_reconnects_for_headers(async_runner, mode):
  with imap_server(mode) as server:
    page = search(async_runner, server, "账单")
    assert [hit.locator["uid"] for hit in page.hits] == [1]
    assert page.scope == "INBOX (subject and sender only)"
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 2
    assert sum(b" TEXT " in line for line in server.commands) == 2
    assert server.commands.index(
      b'EXAMINE "INBOX"', server.commands.index(b'EXAMINE "INBOX"') + 1
    ) < next(i for i, line in enumerate(server.commands) if b" SUBJECT " in line)


@pytest.mark.parametrize(
  ("mode", "query", "uid", "scope"),
  [("subject-only", "账单", 1, "subject"), ("sender-only", "bill", 2, "sender")],
)
def test_header_fields_degrade_independently(async_runner, mode, query, uid, scope):
  with imap_server(mode) as server:
    page = search(async_runner, server, query)
    assert [hit.locator["uid"] for hit in page.hits] == [uid]
    assert page.coverage == "partial"
    assert page.scope == f"INBOX ({scope} only)"


@pytest.mark.parametrize(
  ("count", "expected_fetches", "expected_uids"), [(30, 2, [1]), (62, 3, [])]
)
def test_header_candidates_are_verified_in_bounded_batches(
  async_runner, count, expected_fetches, expected_uids
):
  with imap_server("broad-headers") as server:
    server.messages = {1: MESSAGES[1], **{uid: MESSAGES[4] for uid in range(2, count + 1)}}
    page = search(async_runner, server, "账单", limit=1)
    assert [hit.locator["uid"] for hit in page.hits] == expected_uids
    assert page.coverage == "partial"
    assert (
      sum(line.startswith(b"UID FETCH ") for line in server.commands) == expected_fetches
    )


@pytest.mark.parametrize("mode", ["normal", "strict"])
def test_compliant_body_search_and_limit(async_runner, mode):
  with imap_server(mode) as server:
    page = search(async_runner, server, "bodytoken")
    assert page.coverage == "complete"
    assert page.scope == "INBOX"
    assert [hit.locator for hit in page.hits] == [
      {"uid": 3, "uid_validity": 42, "mailbox": "INBOX"}
    ]
    page = search(async_runner, server, "example.test")
    assert page.coverage == "complete"
    assert [hit.locator["uid"] for hit in page.hits] == [5, 4, 3, 2, 1]
    page = search(async_runner, server, "账单", limit=1)
    assert page.coverage == "partial"
    assert page.scope == "INBOX"
    assert [hit.locator["uid"] for hit in page.hits] == [3]
    assert ("账单" in server.literals) == (mode == "strict")
    assert not any(
      b" SUBJECT " in line or b" FROM " in line
      for line in server.commands
      if b"SEARCH" in line
    )


def test_search_escapes_quoted_arguments_and_rejects_line_breaks(async_runner):
  with imap_server("broken") as server:
    page = search(async_runner, server, '"quote" \\ tail')
    assert [hit.locator["uid"] for hit in page.hits] == [5]
    assert b'UID SEARCH SUBJECT "\\"quote\\" \\\\ tail"' in server.commands
    command_count = len(server.commands)
    with pytest.raises(pydantic.ValidationError):
      search(async_runner, server, "token\r\nA000 UID SEARCH ALL")
    assert len(server.commands) == command_count


@pytest.mark.parametrize(
  ("mode", "mailbox", "expected"),
  [
    ("auth", "INBOX", ("authentication_failed", "LoginError")),
    ("unsupported", "INBOX", ("unsupported_protocol", "IMAP4.error")),
    ("normal", "Absent", ("not_found", "SourceSearchError")),
    ("normal", "Trash", ("not_found", "SourceSearchError")),
    ("removed", "INBOX", ("not_found", "SourceSearchError")),
  ],
)
def test_search_errors_and_logs_are_safe(async_runner, caplog, mode, mailbox, expected):
  code, error_type = expected
  query = "private-search-term"
  caplog.set_level("DEBUG")
  with imap_server(mode) as server, pytest.raises(SourceSearchError) as failure:
    search(async_runner, server, query, mailbox=mailbox)
  assert failure.value.code == code
  assert error_type in caplog.text
  for private in (USERNAME, TEST_SECRET, "127.0.0.1", query):
    assert private not in str(failure.value)
    assert private not in caplog.text


@pytest.mark.parametrize("deadline", ["operation", "overall"])
def test_search_deadlines(async_runner, monkeypatch, caplog, deadline):
  if deadline == "operation":
    monkeypatch.setattr(live_search, "IMAP_OPERATION_TIMEOUT", 0.3)
    delays = {b"LIST": 0.6}
  else:
    monkeypatch.setattr(mail_source, "MAIL_SEARCH_TIMEOUT", 0.5)
    delays = {b"LOGIN": 0.3, b"LIST": 0.3}
  with imap_server("normal", delays) as server, pytest.raises(SourceSearchError) as failure:
    search(async_runner, server, "bodytoken")
  assert failure.value.code == "timeout"
  assert "TimeoutError" in caplog.text
  assert not any(b"SEARCH" in line for line in server.commands)


def test_search_diagnostics_distinguish_scope_and_result_limit(async_runner, monkeypatch):
  from inkcre_core.libs.obsrv import telemetry
  from inkcre_core.libs.obsrv.runtime import _METADATA

  events = []

  def record(name, attributes, **kwargs):
    if name == "mail.search":
      assert attributes.keys() <= _METADATA
      assert not any(
        word in str(attributes)
        for word in (USERNAME, TEST_SECRET, "账单", "INBOX", "Bank", "example.test")
      )
      events.append(attributes)

  monkeypatch.setattr(telemetry, "record_event", record)
  with imap_server("broken") as server:
    page = search(async_runner, server, "账单")
    assert page.coverage == "partial"
    event = events[-1]
    assert event["inkcre.mail.fallback"] == "probe_matched"
    assert event["inkcre.mail.mode"] == "subject_sender"
    assert (
      event["inkcre.mail.probe_count"] == event["inkcre.mail.text_count"] == len(MESSAGES)
    )
    assert event["inkcre.mail.hit_count"] == event["inkcre.mail.candidate_count"] == 1
    for stage in (
      "connect",
      "login",
      "select",
      "folders",
      "text",
      "probe",
      "headers",
      "fetch",
    ):
      assert event[f"inkcre.mail.{stage}_ms"] >= 0
  with imap_server("normal") as server:
    page = search(async_runner, server, "账单", limit=1)
    assert page.coverage == "partial"
    event = events[-1]
    assert event["inkcre.mail.mode"] == "text"
    assert event["inkcre.mail.candidate_count"] == 2
    assert event["inkcre.mail.checked_count"] == event["inkcre.mail.limit"] == 1
    assert "inkcre.mail.fallback" not in event
    assert "inkcre.mail.headers_ms" not in event
