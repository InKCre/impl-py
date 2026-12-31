import asyncio
from contextlib import contextmanager, suppress
from email.header import Header
import re
import socketserver
from threading import Thread
import time

from imapclient import IMAPClient
import pydantic
import pytest

from extensions.mail import Extension, adapter, live_search, source as mail_source
from extensions.mail.schema import IMAPParameters
from extensions.mail.source import MailSearchInput, Source
from inkcre_core.business.source import SourceSearchError
from inkcre_core.libs.obsrv import telemetry
from inkcre_core.libs.obsrv.runtime import _METADATA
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

  def count(self, prefix: bytes) -> int:
    return sum(command.startswith(prefix) for command in self.commands)

  def access(self, password=TEST_SECRET):
    return IMAPParameters(
      host=self.host,
      port=self.server_address[1],
      security="plain",
      username=USERNAME,
      password=password,
    )


class SearchHandler(socketserver.StreamRequestHandler):
  def handle(self):
    assert isinstance(self.server, SearchServer)
    self.imap = self.server
    with suppress(BrokenPipeError, ConnectionResetError):
      self.exchange()

  def exchange(self):
    server = self.imap
    self.wfile.write(b"* OK fake IMAP ready\r\n")
    while request := self.rfile.readline():
      tag, command = request.rstrip(b"\r\n").split(b" ", 1)
      server.commands.append(command)
      if delay := server.delays.get(command.split()[0]):
        time.sleep(delay)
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
    server = self.imap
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

    ignored = server.mode == "broad-headers" or (
      combined is not None and server.mode == "ignore-combined"
    )
    if field == b"TEXT":
      ignored = (
        ignored
        or server.mode in {"broken", "subject-only", "sender-only"}
        or (
          server.mode == "shape"
          and not word.isascii()
          and len(word) == 5
          and word[2] == " "
        )
      )
    if ignored:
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
    server = self.imap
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


async def search(  # noqa: PLR0913
  server,
  query,
  *,
  source_id=1,
  source_block=None,
  password=TEST_SECRET,
  exclude=False,
  **options,
):
  source = SourceModel(
    id=source_id,
    block=source_block,
    type="mail",
    config={
      "parameters": server.access(password).model_dump(),
      "excluded_mailboxes": {"names": ["INBOX"]} if exclude else {},
    },
  )
  return await Source(_id=source_id).search(source, MailSearchInput(query=query, **options))


def uids(*pages):
  return [hit.locator["uid"] for page in pages for hit in page.hits]


@pytest.fixture
def events(monkeypatch):
  recorded = []

  def record(name, attributes, **_):
    if name == "mail.search":
      recorded.append(attributes)

  monkeypatch.setattr(telemetry, "record_event", record)
  yield recorded
  # Check outside the exporter: a diagnostic failure must not stop the search.
  for attributes in recorded:
    assert attributes.keys() <= _METADATA
    for private in (USERNAME, TEST_SECRET, "账单", "INBOX", "Bank", "example.test"):
      assert private not in str(attributes)


async def test_ignored_text_uses_quoted_headers_and_rejects_line_breaks():
  with imap_server("broken") as server:
    for query, expected in (
      ("账单", [1]),
      ("bill", [2]),
      ("不存在", []),
      ("missing", []),
      ("bodytoken", []),
      (r'"quote" \ tail', [5]),
    ):
      page = await search(server, query, mailbox="inbox")
      assert uids(page) == expected
      assert page.coverage == "partial"
      assert page.scope == "INBOX (subject and sender only)"
    assert any(b'SUBJECT "' + "账单".encode() + b'"' in line for line in server.commands)
    assert not any(re.search(rb"\{\d+\}$", line) for line in server.commands)
    assert b'UID SEARCH SUBJECT "\\"quote\\" \\\\ tail"' in server.commands
    command_count = len(server.commands)
    with pytest.raises(pydantic.ValidationError):
      await search(server, "token\r\nA000 UID SEARCH ALL")
    assert len(server.commands) == command_count


async def test_text_probe_matches_query_shape():
  with imap_server("shape") as server:
    server.messages = {**MESSAGES, 6: ("每月 账单", "Bank <notice@example.test>", "")}
    page = await search(server, "每月 账单")
    assert uids(page) == [6]
    assert page.scope == "INBOX (subject and sender only)"


@pytest.mark.parametrize("mode", ["literal-abort", "literal-early"])
async def test_text_literal_abort_reconnects_for_headers(mode):
  with imap_server(mode) as server:
    page = await search(server, "账单")
    assert uids(page) == [1]
    assert page.scope == "INBOX (subject and sender only)"
    assert server.count(b"LOGIN ") == 2
    assert sum(b" TEXT " in line for line in server.commands) == 2
    assert server.commands.index(
      b'EXAMINE "INBOX"', server.commands.index(b'EXAMINE "INBOX"') + 1
    ) < next(i for i, line in enumerate(server.commands) if b" SUBJECT " in line)


@pytest.mark.parametrize(
  ("mode", "query", "uid", "scope"),
  [("subject-only", "账单", 1, "subject"), ("sender-only", "bill", 2, "sender")],
)
async def test_header_fields_degrade_independently(mode, query, uid, scope):
  with imap_server(mode) as server:
    page = await search(server, query)
    assert uids(page) == [uid]
    assert page.coverage == "partial"
    assert page.scope == f"INBOX ({scope} only)"


@pytest.mark.parametrize(
  ("count", "expected_fetches", "expected_uids"), [(30, 2, [1]), (62, 3, [])]
)
async def test_header_candidates_are_verified_in_bounded_batches(
  count, expected_fetches, expected_uids
):
  with imap_server("broad-headers") as server:
    server.messages = {1: MESSAGES[1], **{uid: MESSAGES[4] for uid in range(2, count + 1)}}
    page = await search(server, "账单", limit=1)
    assert uids(page) == expected_uids
    assert page.coverage == "partial"
    assert server.count(b"UID FETCH ") == expected_fetches
    if count == 62:
      assert not page.hits and page.next_cursor
      page = await search(server, "账单", cursor=page.next_cursor, limit=1)
      assert uids(page) == [1]
    assert page.next_cursor is None


async def test_mail_search_continues_after_last_scanned_uid():
  with imap_server("normal") as server:
    server.messages = {i: MESSAGES[3] for i in range(1, 46)}
    first = await search(server, "账单", limit=21)
    assert uids(first) == list(range(45, 24, -1))
    assert first.next_cursor and "账单" not in first.next_cursor
    server.messages[46] = MESSAGES[1]
    del server.messages[24]
    second = await search(server, "账单", limit=50, cursor=first.next_cursor)
    assert uids(second) == list(range(23, 0, -1))
    assert second.next_cursor is None
    for term, source_id in [("不同", 1), ("账单", 2)]:
      with pytest.raises(SourceSearchError, match="cursor"):
        await search(server, term, cursor=first.next_cursor, source_id=source_id)
    server.validity += 1
    with pytest.raises(SourceSearchError, match="cursor"):
      await search(server, "账单", cursor=first.next_cursor)


async def test_mail_byte_budget_splits_pages_without_losing_hits():
  from inkcre_core.business.source.search import SOURCE_SEARCH_INLINE_BYTES

  with imap_server("normal") as server:
    subject = "账单" + "长" * 400
    server.messages = {i: (subject, "Bank", "") for i in range(1, 53)}
    found = []
    cursor = None
    while True:
      page = await search(server, "账单", limit=100, cursor=cursor)
      assert len(page.model_dump_json().encode()) <= SOURCE_SEARCH_INLINE_BYTES
      assert page.hits and len(page.hits) < 52
      assert page.coverage == "complete"
      found.extend(uids(page))
      assert len(found) <= 52
      if not page.next_cursor:
        break
      assert cursor != page.next_cursor
      cursor = page.next_cursor
    assert found == list(range(52, 0, -1))


@pytest.mark.parametrize("mode", ["normal", "broad-headers"])
async def test_page_ends_before_another_fetch_would_exceed_deadline(
  monkeypatch, mode, events
):
  with pooled_server(monkeypatch, mode) as server:
    server.messages = {1: MESSAGES[1], **{i: MESSAGES[3] for i in range(2, 44)}}
    with monkeypatch.context() as patch:
      # Enough for a fast first batch, less than one full IMAP operation timeout.
      patch.setattr(mail_source, "MAIL_SEARCH_TIMEOUT", 2)
      first = await search(server, "账单", limit=100)
    assert first.next_cursor
    assert len(first.hits) == (20 if mode == "normal" else 0)
    assert events[-1]["reason"] == "fetch_budget"
    assert events[-1]["inkcre.mail.checked_count"] == 20
    assert server.count(b"UID FETCH ") == 1
    second = await search(server, "账单", limit=100, cursor=first.next_cursor)
    assert second.next_cursor is None and "reason" not in events[-1]
    assert server.count(b"LOGIN ") == 1
    expected = list(range(43, 0, -1)) if mode == "normal" else [1]
    assert uids(first, second) == expected


@pytest.mark.parametrize("failure", ["worker_timeout", "socket_timeout", "disconnect"])
async def test_interrupted_later_fetch_preserves_progress_and_discards_socket(
  monkeypatch, failure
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
    first = await search(server, "账单", limit=100)
    assert first.next_cursor and len(first.hits) == 20
    assert calls == 2
    second = await search(server, "账单", limit=100, cursor=first.next_cursor)
    assert second.next_cursor is None
    assert uids(first, second) == list(range(37, 0, -1))
    assert server.count(b"LOGIN ") == 2


async def test_failed_first_fetch_reports_timeout_instead_of_an_empty_page(monkeypatch):
  def fail(*args, **kwargs):
    raise TimeoutError

  monkeypatch.setattr(IMAPClient, "fetch", fail)
  with pooled_server(monkeypatch, "normal") as server:
    with pytest.raises(SourceSearchError) as error:
      await search(server, "账单", limit=100)
    assert error.value.code == "timeout"
    assert server.count(b"LOGIN ") == 1


@pytest.mark.parametrize("mode", ["normal", "strict"])
async def test_compliant_body_search_and_limit(mode, events):
  with imap_server(mode) as server:
    page = await search(server, "bodytoken")
    assert page.coverage == "complete"
    assert page.scope == "INBOX"
    assert [hit.locator for hit in page.hits] == [
      {"uid": 3, "uid_validity": 42, "mailbox": "INBOX"}
    ]
    page = await search(server, "example.test")
    assert page.coverage == "complete"
    assert uids(page) == [5, 4, 3, 2, 1]
    page = await search(server, "账单", limit=1)
    assert page.coverage == "complete" and page.next_cursor
    assert page.scope == "INBOX"
    assert uids(page) == [3]
    assert ("账单" in server.literals) == (mode == "strict")
    event = events[-1]
    assert event["inkcre.mail.mode"] == "text"
    assert event["inkcre.mail.candidate_count"] == 2
    assert event["inkcre.mail.has_more"] == 1
    assert event["inkcre.mail.checked_count"] == event["inkcre.mail.limit"] == 1
    assert "inkcre.mail.fallback" not in event
    assert "inkcre.mail.headers_ms" not in event
    assert not any(
      b" SUBJECT " in line or b" FROM " in line
      for line in server.commands
      if b"SEARCH" in line
    )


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
async def test_search_errors_and_logs_are_safe(caplog, mode, mailbox, expected):
  code, error_type = expected
  query = "private-search-term"
  caplog.set_level("DEBUG")
  with imap_server(mode) as server, pytest.raises(SourceSearchError) as failure:
    await search(server, query, mailbox=mailbox)
  assert failure.value.code == code
  assert error_type in caplog.text
  for private in (USERNAME, TEST_SECRET, "127.0.0.1", query):
    assert private not in str(failure.value)
    assert private not in caplog.text


async def test_collection_discards_login_echoes(caplog):
  caplog.set_level("DEBUG")
  with imap_server("auth") as server, pytest.raises(adapter.MailAdapterError) as failed:
    async with adapter.IMAPAdapter(server.access()):
      pytest.fail("login should have failed")
  for private in (USERNAME, TEST_SECRET):
    assert private not in str(failed.value)
    assert private not in caplog.text


@pytest.mark.parametrize("deadline", ["operation", "overall"])
async def test_search_deadlines(monkeypatch, caplog, deadline):
  if deadline == "operation":
    monkeypatch.setattr(live_search, "IMAP_OPERATION_TIMEOUT", 0.3)
    delays = {b"LIST": 0.6}
  else:
    monkeypatch.setattr(mail_source, "MAIL_SEARCH_TIMEOUT", 0.5)
    delays = {b"LOGIN": 0.3, b"LIST": 0.3}
  with imap_server("normal", delays) as server, pytest.raises(SourceSearchError) as failure:
    await search(server, "bodytoken")
  assert failure.value.code == "timeout"
  assert "TimeoutError" in caplog.text
  assert not any(b"SEARCH" in line for line in server.commands)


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
    adapter, "IMAPClient", lambda host, **kw: IMAPClient("127.0.0.1", **kw)
  )


async def test_qq_combines_body_and_headers_without_trusting_coverage(
  monkeypatch, local_imap, events
):
  with pooled_server(monkeypatch, "normal") as server:
    server.host = "IMAP.QQ.COM."

    page = await search(server, "账单")
    assert uids(page) == [3, 1]
    assert page.scope == "INBOX (server search: body, subject, sender)"
    assert page.coverage == "partial"
    assert page.next_cursor is None
    assert events[-1]["inkcre.mail.mode"] == "qq_body_subject_sender"
    assert events[-1]["inkcre.mail.probe_count"] == 0
    assert sum(b"OR BODY " in cmd for cmd in server.commands) == 2
    server.commands.clear()
    missing = await search(server, "无此")
    assert not missing.hits and missing.coverage == "partial"
    assert uids(await search(server, "账单")) == [3, 1]
    assert sum(b"OR BODY " in cmd for cmd in server.commands) == 2
    assert "inkcre.mail.probe_count" not in events[-1]
    assert uids(await search(server, "bill")) == [2]
    assert uids(await search(server, r'"quote" \ tail')) == [5]
    assert not any(b" TEXT " in cmd for cmd in server.commands)
    assert not server.literals


@pytest.mark.parametrize("mode", ["reject-combined", "ignore-combined"])
async def test_qq_unusable_combination_verifies_headers(local_imap, mode):
  with imap_server(mode) as server:
    server.host = "imap.qq.com"
    page = await search(server, "账单")
    assert page.scope == "INBOX (subject and sender only)"
    assert page.coverage == "partial"
    assert uids(page) == [1]
    assert any(b"OR BODY " in cmd for cmd in server.commands)
    assert not server.literals


async def test_qq_short_probe_cannot_hide_body_hits(monkeypatch, local_imap):
  # A real inbox can contain every common two-character probe.
  monkeypatch.setattr(live_search, "search_probe", lambda _: "校验")
  with imap_server("normal") as server:
    server.host = "imap.qq.com"
    server.messages = {**MESSAGES, 6: ("校验", "Bank", "")}
    page = await search(server, "账单")
    assert uids(page) == [3, 1]
    commands = [cmd for cmd in server.commands if b"OR BODY " in cmd]
    assert len(commands) == 2
    assert all(b"CHARSET UTF-8" in cmd for cmd in commands)
    assert len(commands[1]) > len(commands[0])

    server.mode = "ignore-combined"
    server.commands.clear()
    page = await search(server, "账单")
    assert uids(page) == [1]
    assert any(b"OR BODY " in cmd and "校验".encode() in cmd for cmd in server.commands)


async def test_qq_host_match_is_exact(local_imap):
  with imap_server("normal") as server:
    server.host = "imap.qq.com.example.test"
    page = await search(server, "bodytoken")
    assert page.coverage == "complete"
    assert any(b" TEXT " in cmd for cmd in server.commands)
    assert not any(b"OR BODY " in cmd for cmd in server.commands)


async def test_reuse_omits_login_and_probe_but_reads_fresh_headers(monkeypatch, events):
  with pooled_server(monkeypatch) as server:
    first = await search(server, "账单")
    assert uids(first) == [1]
    server.messages = {**MESSAGES, 6: ("新账单", "Example", "")}
    server.commands.clear()
    second = await search(server, "账单")
    assert second.coverage == "partial"
    assert uids(second) == [6, 1]
    assert not (await search(server, "测试")).hits
    assert server.count(b"LIST ") == 2
    assert server.commands.count(b'EXAMINE "INBOX"') == 2
    assert not any(
      b" TEXT " in line or line.startswith(b"LOGIN ") for line in server.commands
    )
    event = events[0]
    assert event["inkcre.mail.fallback"] == "probe_matched"
    assert event["inkcre.mail.mode"] == "subject_sender"
    assert (
      event["inkcre.mail.probe_count"] == event["inkcre.mail.text_count"] == len(MESSAGES)
    )
    assert event["inkcre.mail.hit_count"] == event["inkcre.mail.candidate_count"] == 1
    stages = ("connect", "login", "select", "folders", "text", "probe", "headers", "fetch")
    assert all(event[f"inkcre.mail.{stage}_ms"] >= 0 for stage in stages)
    assert events[1]["inkcre.mail.fallback"] == "cached_probe_match"
    for key in ("login_ms", "text_ms", "probe_ms", "probe_count"):
      assert f"inkcre.mail.{key}" not in events[1]
    assert "inkcre.mail.fetch_ms" not in events[2]


async def test_text_support_is_scoped_and_rechecked_on_all_mail(monkeypatch):
  with pooled_server(monkeypatch, "normal") as server:
    for _ in range(2):
      page = await search(server, "账单")
      assert page.coverage == "complete"
      assert uids(page) == [3, 1]
    assert sum(b" TEXT " in line for line in server.commands) == 3
    server.mode = "broken"
    assert (await search(server, "账单")).coverage == "partial"
    server.mode = "normal"
    assert (await search(server, "bodytoken")).coverage == "complete"
    server.validity += 1
    restored = await search(server, "账单")
    assert (
      restored.coverage == "complete" and restored.hits[0].locator["uid_validity"] == 43
    )


async def test_reuse_checks_credentials_source_and_exclusions(monkeypatch):
  with pooled_server(monkeypatch) as server:
    await search(server, "账单")
    await search(server, "账单", source_id=2)
    await search(server, "账单", password="rotated")
    assert server.count(b"LOGIN ") == 3
    server.commands.clear()
    with pytest.raises(SourceSearchError) as failure:
      await search(server, "账单", password="rotated", exclude=True)
    assert failure.value.code == "not_found"
    assert len(server.commands) == 1 and server.commands[0].startswith(b"LIST ")
    await search(server, "账单", password="rotated")
    assert any(line.startswith(b"LOGIN ") for line in server.commands)


@pytest.mark.parametrize("warm", [False, True], ids=["fresh", "idle"])
async def test_authenticated_disconnect_retries_once(monkeypatch, warm):
  with pooled_server(monkeypatch) as server:
    if warm:
      await search(server, "账单")
    server.drop_lists = 1
    assert (await search(server, "账单")).hits
    assert server.count(b"LOGIN ") == 2
    server.drop_lists = 2
    with pytest.raises(SourceSearchError):
      await search(server, "账单", source_id=1 if warm else 2)
    assert server.count(b"LOGIN ") == (3 if warm else 4)


async def test_concurrent_searches_do_not_share_an_inflight_connection(monkeypatch):
  with pooled_server(monkeypatch) as server:
    await search(server, "账单")
    first, second = await asyncio.gather(search(server, "账单"), search(server, "bill"))
    assert uids(first) == [1]
    assert uids(second) == [2]
    await search(server, "账单")
    assert server.count(b"LOGIN ") == 2
    await Extension.on_close()
    assert Extension.search_sessions is None


@pytest.mark.parametrize("bound", ["IDLE_SECONDS", "SESSION_LIFETIME"])
async def test_expired_sessions_are_not_reused(monkeypatch, bound):
  monkeypatch.setattr(live_search, bound, 0)
  with pooled_server(monkeypatch) as server:
    await search(server, "账单")
    await search(server, "账单")
    assert server.count(b"LOGIN ") == 2


async def test_timed_out_worker_is_not_retried_or_returned_to_pool(monkeypatch):
  with pooled_server(monkeypatch) as server:
    await search(server, "账单")
    with monkeypatch.context() as patch:
      patch.setattr(live_search, "IMAP_OPERATION_TIMEOUT", 0.1)
      server.delays[b"LIST"] = 0.3
      with pytest.raises(SourceSearchError) as failure:
        await search(server, "账单")
      assert failure.value.code == "timeout"
      assert server.count(b"LOGIN ") == 1
    server.delays.clear()
    assert (await search(server, "账单")).hits
    assert server.count(b"LOGIN ") == 2


async def test_idle_capacity_evicts_oldest_source(monkeypatch):
  monkeypatch.setattr(live_search, "MAX_IDLE_SESSIONS", 1)
  with pooled_server(monkeypatch) as server:
    for source_id in (1, 2, 2, 1):
      await search(server, "账单", source_id=source_id)
    assert server.count(b"LOGIN ") == 3


@pytest.mark.database
async def test_search_links_only_collected_exact_occurrences(empty_graph, monkeypatch):
  from tests.sql_trace import record_sql
  from inkcre_core.business.info_base.resolver.text import TextResolver
  from extensions.mail.reconcile import MailGraphReconciler
  from extensions.mail.schema import (
    BodyFact,
    MimePartFact,
    CanonicalMimePart,
    CanonicalEmail,
    CanonicalMailbox,
    MailboxFact,
    MessageFact,
  )
  from inkcre_core.persistence.source.uow import source_uow
  from inkcre_core.schemas.info_base.block import BlockForm

  with imap_server("normal") as server:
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
      page = await search(server, "账单", source_block=anchor.id)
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
          bodies=(BodyFact(part_id="1", media_type="text/plain", content="本月交易清单"),),
          mime_parts=(
            MimePartFact(
              part_id="2",
              role="attachment",
              metadata=CanonicalMimePart(
                media_type="application/zip", filename="archive.zip"
              ),
            ),
          ),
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
    with record_sql() as one:
      assert await hits() == {3: None, 1: email.id}

    async with source_uow() as uow:
      other = await MailGraphReconciler(uow, anchor).reconcile_message(
        mailbox,
        MessageFact(
          uid=3,
          uid_validity=server.validity,
          root=CanonicalEmail(message_id="third@example.test"),
          bodies=(BodyFact(part_id="1", media_type="text/plain", content="stale-body"),),
        ),
      )

    get_text = TextResolver.get_text

    async def read_body(self, *, materialize_missing):
      assert materialize_missing is False
      if self._block.content == "stale-body":
        raise ValueError("stale archived body")
      return await get_text(self, materialize_missing=False)

    monkeypatch.setattr(TextResolver, "get_text", read_body)
    with record_sql() as two:
      bad, good = (await search(server, "账单", source_block=anchor.id)).hits
    assert len(two) == len(one)
    assert good.block == email.id and good.excerpt is not None
    assert good.excerpt.startswith("本月交易清单")
    assert "archive.zip [part " in good.excerpt
    assert other.id is not None and bad.block == other.id
    assert bad.excerpt and "News" in bad.excerpt


async def test_fetch_part_checks_uid_validity_before_fetch(monkeypatch):
  from unittest.mock import MagicMock
  from extensions.mail.adapter import IMAPAdapter, MailAdapterError
  from extensions.mail.schema import IMAPParameters, CanonicalMailbox, MailboxFact

  adapter = IMAPAdapter(
    IMAPParameters(host="mail.invalid", username="test", password="test")
  )
  client = MagicMock()
  client.select_folder.return_value = {b"UIDVALIDITY": 43}
  monkeypatch.setattr(adapter, "_connected", lambda: client)
  with pytest.raises(MailAdapterError, match="UIDVALIDITY changed"):
    await adapter.fetch_part(
      MailboxFact(mailbox=CanonicalMailbox(name="INBOX"), uid_validity=42), 1, "2"
    )
  client.select_folder.assert_called_once_with("INBOX", readonly=True)
  client.fetch.assert_not_called()
