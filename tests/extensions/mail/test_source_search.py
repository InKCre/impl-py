import asyncio
import re
from socketserver import StreamRequestHandler, TCPServer
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from extensions.mail.adapter import IMAPAdapter
from extensions.mail.schema import IMAPParameters, MailboxExclusionPolicy


@pytest.mark.parametrize(
  "match_sequences, expected_windows, expected_sequences, coverage",
  [
    (range(1, 11001), [(6905, 11000)], [11000], "partial"),
    ([100, 7000], [(6905, 11000), (2809, 6904), (1, 2808)], [7000], "partial"),
    ([7000], [(6905, 11000), (2809, 6904), (1, 2808)], [7000], "complete"),
  ],
)
def test_source_search_bounds_wire_responses(
  match_sequences, expected_windows, expected_sequences, coverage
):
  def uid(sequence):
    return 4_000_000_000 + sequence * 2

  windows = []
  response_sizes = []
  fetched = []

  class IMAPHandler(StreamRequestHandler):
    def handle(self):
      self.wfile.write(b"* OK Loopback IMAP ready\r\n")
      while line := self.rfile.readline():
        tag, command = line.rstrip(b"\r\n").split(b" ", 1)
        name = command.split()[0]
        match name:
          case b"CAPABILITY":
            self.wfile.write(b"* CAPABILITY IMAP4rev1\r\n")
          case b"LOGIN":
            pass
          case b"LIST":
            self.wfile.write(b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n')
          case b"EXAMINE":
            self.wfile.write(b"* 11000 EXISTS\r\n* OK [UIDVALIDITY 42] Stable UIDs\r\n")
          case b"UID" if command.startswith(b"UID SEARCH "):
            window = re.fullmatch(rb'UID SEARCH (\d+):(\d+) TEXT "?needle"?', command)
            assert window is not None
            start, end = map(int, window.groups())
            windows.append((start, end))
            found = [
              str(uid(sequence)).encode()
              for sequence in match_sequences
              if start <= sequence <= end
            ]
            response = b" ".join([b"* SEARCH", *found]) + b"\r\n"
            response_sizes.append(len(response))
            self.wfile.write(response)
          case b"UID" if command.startswith(b"UID FETCH "):
            argument = command.split()[2]
            assert b"BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)]<0.4096>" in command
            fetched.extend(map(int, argument.split(b",")))
            for identity in fetched:
              sequence = (identity - 4_000_000_000) // 2
              body = b"Subject: Loopback hit\r\nFrom: search@example.test\r\n\r\n"
              self.wfile.write(
                f"* {sequence} FETCH (UID {identity} "
                f"BODY[HEADER.FIELDS (SUBJECT FROM)]<0> {{{len(body)}}}\r\n".encode()
                + body
                + b' INTERNALDATE "12-Dec-2026 09:00:00 +0000")\r\n'
              )
          case b"LOGOUT":
            self.wfile.write(b"* BYE Closing\r\n" + tag + b" OK Logout\r\n")
            return
          case _:
            raise AssertionError(f"Unexpected IMAP command: {command!r}")
        self.wfile.write(tag + b" OK " + name + b" completed\r\n")

  with TCPServer(("127.0.0.1", 0), IMAPHandler) as server:
    worker = Thread(target=server.handle_request, daemon=True)
    worker.start()

    async def search():
      params = IMAPParameters(
        host="127.0.0.1",
        port=server.server_address[1],
        security="plain",
        username="test",
        password="test",
      )
      async with IMAPAdapter(params, timeout_seconds=3) as adapter:
        return await adapter.search_mailbox("inbox", "needle", 1, MailboxExclusionPolicy())

    page = asyncio.run(search())
    worker.join(timeout=3)

  assert windows == expected_windows
  assert max(response_sizes) < 64 * 1024
  expected_uids = [uid(sequence) for sequence in expected_sequences]
  assert fetched == expected_uids
  assert page.scope == "INBOX" and page.coverage == coverage
  assert [hit.locator for hit in page.hits] == [
    {"mailbox": "INBOX", "uid_validity": 42, "uid": identity} for identity in expected_uids
  ]
  assert [hit.label for hit in page.hits] == ["Loopback hit"]


def test_cancelled_source_search_does_not_request_more_windows(monkeypatch):
  windows = []
  adapter = IMAPAdapter(IMAPParameters(host="localhost", username="test", password="test"))
  monkeypatch.setattr(adapter, "_discover_mailboxes", lambda *_: ((None, 11000),))

  async def cancel_search():
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def search(conditions, *, charset):
      windows.append(conditions[0])
      loop.call_soon_threadsafe(started.set)
      assert release.wait(3)
      return []

    monkeypatch.setattr(adapter, "_connected", lambda: SimpleNamespace(search=search))
    task = asyncio.create_task(
      adapter.search_mailbox("inbox", "needle", 1, MailboxExclusionPolicy())
    )
    await asyncio.wait_for(started.wait(), timeout=3)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
      await task

  asyncio.run(cancel_search())
  assert windows == ["6905:11000"]
