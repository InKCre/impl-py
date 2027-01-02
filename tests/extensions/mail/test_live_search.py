import asyncio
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

from extensions.mail import Extension, live_search, source as mail_source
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
    self.host = "127.0.0.1"
    self.delays = delays
    self.commands = []
    self.literals = []
    self.messages = MESSAGES
    self.validity = 42
    self.drop_lists = 0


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
        if server.drop_lists:
          server.drop_lists -= 1
          return
        self.wfile.write(b'* LIST () "/" "INBOX"\r\n* LIST (\\Trash) "/" "Trash"\r\n')
      elif command == b'EXAMINE "INBOX"':
        if server.mode == "removed":
          reply = b"NO [NONEXISTENT] mailbox removed"
        else:
          self.wfile.write(
            b"* %d EXISTS\r\n* OK [UIDVALIDITY %d] valid\r\n"
            % (len(server.messages), server.validity)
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
    if criteria.startswith(b"ON "):
      self.wfile.write(b"* SEARCH 1 2 3\r\n")
      return b"OK search"
    combined = re.fullmatch(
      rb'(CHARSET UTF-8 )?OR BODY (".*") OR SUBJECT \2 FROM \2', criteria
    )
    if combined:
      if server.mode == "reject-combined":
        return b"BAD unsupported OR"
      criteria = (combined[1] or b"") + b"TEXT " + combined[2]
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

    if (
      server.mode == "broad-headers"
      or (combined and server.mode == "ignore-combined")
      or (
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


async def query_mail(  # noqa: PLR0913
  server,
  query,
  *,
  source_id=1,
  source_block=None,
  password=TEST_SECRET,
  exclude=False,
  **options,
):
  port = server.server_address[1]
  source = SourceModel(
    id=source_id,
    block=source_block,
    type="mail",
    config={
      "parameters": {
        "host": server.host,
        "port": port,
        "security": "plain",
        "username": USERNAME,
        "password": password,
      },
      "excluded_mailboxes": {"names": ["INBOX"]} if exclude else {},
    },
  )
  return await Source(_id=source_id).search(source, MailSearchInput(query=query, **options))


def search(async_runner, server, query, **kwargs):
  return async_runner.run(query_mail(server, query, **kwargs))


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
    if count == 62:
      assert not page.hits and page.next_cursor
      page = search(async_runner, server, "账单", cursor=page.next_cursor, limit=1)
      assert [hit.locator["uid"] for hit in page.hits] == [1]
    assert page.next_cursor is None


def test_mail_search_continues_after_last_scanned_uid(async_runner):
  with imap_server("normal") as server:
    server.messages = {i: MESSAGES[3] for i in range(1, 46)}
    first = search(async_runner, server, "账单", limit=21)
    assert [h.locator["uid"] for h in first.hits] == list(range(45, 24, -1))
    assert first.next_cursor and "账单" not in first.next_cursor
    server.messages[46] = MESSAGES[1]
    del server.messages[24]
    second = search(async_runner, server, "账单", limit=50, cursor=first.next_cursor)
    assert [h.locator["uid"] for h in second.hits] == list(range(23, 0, -1))
    assert second.next_cursor is None
    for term, source_id in [("不同", 1), ("账单", 2)]:
      with pytest.raises(SourceSearchError, match="cursor"):
        search(async_runner, server, term, cursor=first.next_cursor, source_id=source_id)
    server.validity += 1
    with pytest.raises(SourceSearchError, match="cursor"):
      search(async_runner, server, "账单", cursor=first.next_cursor)


def test_mail_byte_budget_splits_pages_without_losing_hits(async_runner):
  from inkcre_core.business.source.search import SOURCE_SEARCH_INLINE_BYTES

  with imap_server("normal") as server:
    subject = "账单" + "长" * 400
    server.messages = {i: (subject, "Bank", "") for i in range(1, 53)}
    uids = []
    cursor = None
    while True:
      page = search(async_runner, server, "账单", limit=100, cursor=cursor)
      assert len(page.model_dump_json().encode()) <= SOURCE_SEARCH_INLINE_BYTES
      assert page.hits and len(page.hits) < 52
      assert page.coverage == "complete"
      uids.extend(hit.locator["uid"] for hit in page.hits)
      assert len(uids) <= 52
      if not page.next_cursor:
        break
      assert cursor != page.next_cursor
      cursor = page.next_cursor
    assert uids == list(range(52, 0, -1))


@pytest.mark.parametrize("mode", ["normal", "broad-headers"])
def test_page_ends_before_another_fetch_would_exceed_deadline(
  async_runner, monkeypatch, mode
):
  from inkcre_core.libs.obsrv import telemetry

  events = []

  def record(name, attributes, **_):
    if name == "mail.search":
      events.append(attributes)

  monkeypatch.setattr(telemetry, "record_event", record)
  with pooled_server(monkeypatch, mode) as server:
    server.messages = {1: MESSAGES[1], **{i: MESSAGES[3] for i in range(2, 44)}}
    with monkeypatch.context() as patch:
      # Enough for a fast first batch, less than one full IMAP operation timeout.
      patch.setattr(mail_source, "MAIL_SEARCH_TIMEOUT", 2)
      first = search(async_runner, server, "账单", limit=100)
    assert first.next_cursor
    assert len(first.hits) == (20 if mode == "normal" else 0)
    assert events[-1]["reason"] == "fetch_budget"
    assert events[-1]["inkcre.mail.checked_count"] == 20
    assert sum(cmd.startswith(b"UID FETCH ") for cmd in server.commands) == 1
    second = search(async_runner, server, "账单", limit=100, cursor=first.next_cursor)
    assert second.next_cursor is None and "reason" not in events[-1]
    assert sum(cmd.startswith(b"LOGIN ") for cmd in server.commands) == 1
    expected = list(range(43, 0, -1)) if mode == "normal" else [1]
    assert [h.locator["uid"] for h in first.hits + second.hits] == expected


@pytest.mark.parametrize("failure", ["worker_timeout", "socket_timeout", "disconnect"])
def test_interrupted_later_fetch_preserves_progress_and_discards_socket(
  async_runner, monkeypatch, failure
):
  original = IMAPClient.fetch
  calls = 0

  def interrupt_second(client, *args, **kwargs):
    nonlocal calls
    calls += 1
    if calls == 2:
      if failure == "worker_timeout":
        time.sleep(0.45)
      elif failure == "socket_timeout":
        raise TimeoutError
      else:
        raise BrokenPipeError
    return original(client, *args, **kwargs)

  monkeypatch.setattr(IMAPClient, "fetch", interrupt_second)
  monkeypatch.setattr(live_search, "IMAP_OPERATION_TIMEOUT", 0.25)
  with pooled_server(monkeypatch, "normal") as server:
    server.messages = {i: MESSAGES[3] for i in range(1, 38)}
    first = search(async_runner, server, "账单", limit=100)
    assert first.next_cursor and len(first.hits) == 20
    assert calls == 2
    second = search(async_runner, server, "账单", limit=100, cursor=first.next_cursor)
    assert second.next_cursor is None
    assert [h.locator["uid"] for h in first.hits + second.hits] == list(range(37, 0, -1))
    assert sum(cmd.startswith(b"LOGIN ") for cmd in server.commands) == 2


def test_failed_first_fetch_reports_timeout_instead_of_an_empty_page(
  async_runner, monkeypatch
):
  def fail(*args, **kwargs):
    raise TimeoutError

  monkeypatch.setattr(IMAPClient, "fetch", fail)
  with pooled_server(monkeypatch, "normal") as server:
    with pytest.raises(SourceSearchError) as error:
      search(async_runner, server, "账单", limit=100)
    assert error.value.code == "timeout"
    assert sum(cmd.startswith(b"LOGIN ") for cmd in server.commands) == 1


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
    assert page.coverage == "complete" and page.next_cursor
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
    assert page.coverage == "complete" and page.next_cursor
    event = events[-1]
    assert event["inkcre.mail.mode"] == "text"
    assert event["inkcre.mail.candidate_count"] == 2
    assert event["inkcre.mail.has_more"] == 1
    assert event["inkcre.mail.checked_count"] == event["inkcre.mail.limit"] == 1
    assert "inkcre.mail.fallback" not in event
    assert "inkcre.mail.headers_ms" not in event


@contextmanager
def pooled_server(monkeypatch, mode="broken"):
  with imap_server(mode) as server:
    pool = live_search.SearchSessions()
    monkeypatch.setattr(Extension, "search_sessions", pool)
    try:
      yield server
    finally:
      pool.close()


@pytest.fixture
def local_imap(monkeypatch):
  # Exercise the configured hostname and actual wire protocol without external DNS.
  monkeypatch.setattr(
    live_search, "IMAPClient", lambda host, **kw: IMAPClient("127.0.0.1", **kw)
  )


def test_qq_combines_body_and_headers_without_trusting_coverage(
  async_runner, monkeypatch, local_imap
):
  from inkcre_core.libs.obsrv import telemetry

  events = []

  def record(name, attributes, **_):
    if name == "mail.search":
      events.append(attributes)

  monkeypatch.setattr(telemetry, "record_event", record)
  with pooled_server(monkeypatch, "normal") as server:
    server.host = "IMAP.QQ.COM."

    def qq(term):
      return search(async_runner, server, term)

    page = qq("账单")
    assert [hit.locator["uid"] for hit in page.hits] == [3, 1]
    assert page.scope == "INBOX (server search: body, subject, sender)"
    assert page.coverage == "partial"
    assert page.next_cursor is None
    assert events[-1]["inkcre.mail.mode"] == "qq_body_subject_sender"
    assert events[-1]["inkcre.mail.probe_count"] == 0
    assert sum(b"OR BODY " in cmd for cmd in server.commands) == 2
    server.commands.clear()
    missing = qq("无此")
    assert not missing.hits and missing.coverage == "partial"
    assert [hit.locator["uid"] for hit in qq("账单").hits] == [3, 1]
    assert sum(b"OR BODY " in cmd for cmd in server.commands) == 2
    assert "inkcre.mail.probe_count" not in events[-1]
    assert [hit.locator["uid"] for hit in qq("bill").hits] == [2]
    assert [hit.locator["uid"] for hit in qq(r'"quote" \ tail').hits] == [5]
    assert not any(b" TEXT " in cmd for cmd in server.commands)
    assert not server.literals


@pytest.mark.parametrize("mode", ["reject-combined", "ignore-combined"])
def test_qq_unusable_combination_verifies_headers(async_runner, local_imap, mode):
  with imap_server(mode) as server:
    server.host = "imap.qq.com"
    page = search(async_runner, server, "账单")
    assert page.scope == "INBOX (subject and sender only)"
    assert page.coverage == "partial"
    assert [hit.locator["uid"] for hit in page.hits] == [1]
    assert any(b"OR BODY " in cmd for cmd in server.commands)
    assert not server.literals


def test_qq_short_probe_cannot_hide_body_hits(async_runner, monkeypatch, local_imap):
  # A real inbox can contain every common two-character probe.
  monkeypatch.setattr(live_search, "search_probe", lambda _: "校验")
  with imap_server("normal") as server:
    server.host = "imap.qq.com"
    server.messages = {**MESSAGES, 6: ("校验", "Bank", "")}
    page = search(async_runner, server, "账单")
    assert [hit.locator["uid"] for hit in page.hits] == [3, 1]
    commands = [cmd for cmd in server.commands if b"OR BODY " in cmd]
    assert len(commands) == 2
    assert all(b"CHARSET UTF-8" in cmd for cmd in commands)
    assert len(commands[1]) > len(commands[0])

    server.mode = "ignore-combined"
    server.commands.clear()
    page = search(async_runner, server, "账单")
    assert [hit.locator["uid"] for hit in page.hits] == [1]
    assert any(b"OR BODY " in cmd and "校验".encode() in cmd for cmd in server.commands)


def test_qq_host_match_is_exact(async_runner, local_imap):
  with imap_server("normal") as server:
    server.host = "imap.qq.com.example.test"
    page = search(async_runner, server, "bodytoken")
    assert page.coverage == "complete"
    assert any(b" TEXT " in cmd for cmd in server.commands)
    assert not any(b"OR BODY " in cmd for cmd in server.commands)


def test_reuse_omits_login_and_probe_but_reads_fresh_headers(async_runner, monkeypatch):
  from inkcre_core.libs.obsrv import telemetry

  events = []

  def record(name, attributes, **_):
    if name == "mail.search":
      events.append(attributes)

  monkeypatch.setattr(telemetry, "record_event", record)
  with pooled_server(monkeypatch) as server:
    first = search(async_runner, server, "账单")
    assert [h.locator["uid"] for h in first.hits] == [1]
    server.messages = {**MESSAGES, 6: ("新账单", "Example", "")}
    server.commands.clear()
    second = search(async_runner, server, "账单")
    assert second.coverage == "partial"
    assert [h.locator["uid"] for h in second.hits] == [6, 1]
    assert not search(async_runner, server, "测试").hits
    assert sum(line.startswith(b"LIST ") for line in server.commands) == 2
    assert server.commands.count(b'EXAMINE "INBOX"') == 2
    assert not any(
      b" TEXT " in line or line.startswith(b"LOGIN ") for line in server.commands
    )
    assert events[0]["inkcre.mail.fallback"] == "probe_matched"
    assert events[1]["inkcre.mail.fallback"] == "cached_probe_match"
    assert not {
      "inkcre.mail.login_ms",
      "inkcre.mail.text_ms",
      "inkcre.mail.probe_ms",
      "inkcre.mail.probe_count",
    }.intersection(events[1])
    assert "inkcre.mail.fetch_ms" not in events[2]


def test_text_support_is_scoped_and_rechecked_on_all_mail(async_runner, monkeypatch):
  with pooled_server(monkeypatch, "normal") as server:
    for _ in range(2):
      page = search(async_runner, server, "账单")
      assert page.coverage == "complete"
      assert [h.locator["uid"] for h in page.hits] == [3, 1]
    assert sum(b" TEXT " in line for line in server.commands) == 3
    server.mode = "broken"
    assert search(async_runner, server, "账单").coverage == "partial"
    server.mode = "normal"
    assert search(async_runner, server, "bodytoken").coverage == "complete"
    server.validity += 1
    restored = search(async_runner, server, "账单")
    assert (
      restored.coverage == "complete" and restored.hits[0].locator["uid_validity"] == 43
    )


def test_reuse_checks_credentials_source_and_exclusions(async_runner, monkeypatch):
  with pooled_server(monkeypatch) as server:
    search(async_runner, server, "账单")
    search(async_runner, server, "账单", source_id=2)
    search(async_runner, server, "账单", password="rotated")
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 3
    server.commands.clear()
    with pytest.raises(SourceSearchError) as failure:
      search(async_runner, server, "账单", password="rotated", exclude=True)
    assert failure.value.code == "not_found"
    assert len(server.commands) == 1 and server.commands[0].startswith(b"LIST ")
    search(async_runner, server, "账单", password="rotated")
    assert any(line.startswith(b"LOGIN ") for line in server.commands)


def test_disconnected_idle_session_retries_just_once(async_runner, monkeypatch):
  with pooled_server(monkeypatch) as server:
    search(async_runner, server, "账单")
    server.drop_lists = 1
    assert search(async_runner, server, "账单").hits
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 2
    server.drop_lists = 2
    with pytest.raises(SourceSearchError):
      search(async_runner, server, "账单")
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 3


@pytest.mark.parametrize("disconnects", [1, 2])
def test_disconnect_after_fresh_login_retries_once(async_runner, monkeypatch, disconnects):
  with pooled_server(monkeypatch) as server:
    server.drop_lists = disconnects
    if disconnects == 1:
      assert search(async_runner, server, "账单").hits
    else:
      with pytest.raises(SourceSearchError):
        search(async_runner, server, "账单")
    assert sum(cmd.startswith(b"LOGIN ") for cmd in server.commands) == 2


def test_concurrent_searches_do_not_share_an_inflight_connection(async_runner, monkeypatch):
  async def run(server):
    await query_mail(server, "账单")
    first, second = await asyncio.gather(
      query_mail(server, "账单"), query_mail(server, "bill")
    )
    assert [h.locator["uid"] for h in first.hits] == [1]
    assert [h.locator["uid"] for h in second.hits] == [2]
    await query_mail(server, "账单")
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 2
    await Extension.on_close()
    assert Extension.search_sessions is None

  with pooled_server(monkeypatch) as server:
    async_runner.run(run(server))


@pytest.mark.parametrize("bound", ["IDLE_SECONDS", "SESSION_LIFETIME"])
def test_expired_sessions_are_not_reused(async_runner, monkeypatch, bound):
  monkeypatch.setattr(live_search, bound, 0)
  with pooled_server(monkeypatch) as server:
    search(async_runner, server, "账单")
    search(async_runner, server, "账单")
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 2


def test_timed_out_worker_is_not_retried_or_returned_to_pool(async_runner, monkeypatch):
  with pooled_server(monkeypatch) as server:
    search(async_runner, server, "账单")
    with monkeypatch.context() as patch:
      patch.setattr(live_search, "IMAP_OPERATION_TIMEOUT", 0.1)
      server.delays[b"LIST"] = 0.3
      with pytest.raises(SourceSearchError) as failure:
        search(async_runner, server, "账单")
      assert failure.value.code == "timeout"
      assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 1
    server.delays.clear()
    assert search(async_runner, server, "账单").hits
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 2


def test_idle_capacity_evicts_oldest_source(async_runner, monkeypatch):
  monkeypatch.setattr(live_search, "MAX_IDLE_SESSIONS", 1)
  with pooled_server(monkeypatch) as server:
    for source_id in (1, 2, 2, 1):
      search(async_runner, server, "账单", source_id=source_id)
    assert sum(line.startswith(b"LOGIN ") for line in server.commands) == 3


@pytest.mark.database
def test_search_links_only_collected_exact_occurrences(async_runner):
  from extensions.mail.reconcile import MailGraphReconciler
  from extensions.mail.schema import (
    CanonicalEmail,
    CanonicalMailbox,
    MailboxFact,
    MessageFact,
  )
  from inkcre_core.persistence.source.uow import source_uow
  from inkcre_core.schemas.info_base.block import BlockForm

  async def exercise(server):
    async with source_uow() as uow:
      anchor, unrelated = await uow.graph.blocks.create_many(
        BlockForm(resolver="core.text.v1", content=name)
        for name in ("search source", "other source")
      )
      assert anchor.id is not None
      other_graph = MailGraphReconciler(uow, unrelated)
      other_box = await other_graph.ensure_mailbox(
        MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=server.validity)
      )
      await other_graph.reconcile_message(
        other_box,
        MessageFact(
          uid=1,
          uid_validity=server.validity,
          root=CanonicalEmail(message_id="other@example.test"),
        ),
      )

    async def hits():
      page = await query_mail(server, "账单", source_block=anchor.id)
      return {hit.locator["uid"]: hit.block for hit in page.hits}

    assert await hits() == {3: None, 1: None}
    async with source_uow() as uow:
      mail = MailGraphReconciler(uow, anchor)
      mailbox = await mail.ensure_mailbox(
        MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=server.validity)
      )
      email = await mail.reconcile_message(
        mailbox,
        MessageFact(
          uid=1,
          uid_validity=server.validity,
          root=CanonicalEmail(message_id="same@example.test", subject="12 月账单"),
        ),
      )
      await mail.reconcile_message(
        mailbox,
        MessageFact(
          uid=3,
          uid_validity=server.validity - 1,
          root=CanonicalEmail(message_id="stale@example.test"),
        ),
      )
    assert email.id is not None
    assert await hits() == {3: None, 1: email.id}

  with imap_server("normal") as server:
    async_runner.run(exercise(server))


def test_fetch_part_checks_uid_validity_before_fetch(monkeypatch):
  from unittest.mock import MagicMock
  from extensions.mail.adapter import IMAPAdapter, MailAdapterError
  from extensions.mail.schema import IMAPParameters

  adapter = IMAPAdapter(
    IMAPParameters(host="mail.invalid", username="test", password="test")
  )
  client = MagicMock()
  client.select_folder.return_value = {b"UIDVALIDITY": 43}
  monkeypatch.setattr(adapter, "_connected", lambda: client)
  with pytest.raises(MailAdapterError, match="UIDVALIDITY changed"):
    adapter._fetch_part("INBOX", 42, 1, "2")
  client.select_folder.assert_called_once_with("INBOX", readonly=True)
  client.fetch.assert_not_called()


def test_qq_iso_date_adds_verified_receipt_day_without_claiming_completeness(
  async_runner, local_imap
):
  with imap_server("normal") as server:
    server.host = "imap.qq.com"
    page = search(async_runner, server, "2026-12-01")
    assert [hit.locator["uid"] for hit in page.hits] == [3, 2, 1]
    assert page.coverage == "partial" and "received" in (page.scope or "")
    assert not search(async_runner, server, "2026-12-02").hits
