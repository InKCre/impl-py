"""The short-lived IMAP session used for interactive searches."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
import imaplib
import logging
import re
import socket
import time
from typing import Literal
from secrets import choice
from string import ascii_letters, digits

from imapclient import IMAPClient
from imapclient.exceptions import LoginError, ProtocolError

from .schema import IMAPParameters


IMAP_OPERATION_TIMEOUT = 4
MAIL_SEARCH_TIMEOUT = 10
_PRIVATE_IMAP_OPERATION = ContextVar("private_imap_operation", default=False)

# The library's diagnostics can include the host and protocol contents.
logging.getLogger("imapclient.imapclient").addFilter(
  lambda _: not _PRIVATE_IMAP_OPERATION.get()
)


class LiteralSearchAbort(imaplib.IMAP4.abort):
  """The UTF-8 literal retry lost its connection or continuation."""


def search_probe(query: str) -> str:
  # Preserve whitespace and the encoded length of each non-space character.
  alphabets = (ascii_letters + digits, "øñěž", "探测校验", "𠀀𠀁𠀂𠀃")
  return "".join(
    char
    if char.isspace()
    else choice(
      [
        candidate
        for candidate in alphabets[len(char.encode()) - 1]
        if candidate.casefold() != char.casefold()
      ]
    )
    for char in query
  )


def _quoted(value: str) -> bytes:
  if re.search(r"[\x00-\x1f\x7f]", value):
    raise ValueError("Invalid character in IMAP argument")
  return b'"' + value.encode().replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


type SearchPhase = Literal[
  "connect", "login", "folders", "select", "text", "probe", "headers", "fetch"
]


class LiveSearchSession:
  def __init__(self, parameters: IMAPParameters):
    self.parameters = parameters
    self.metrics: dict[str, str | int] = {}
    self.client: IMAPClient | None = None
    self._pending: asyncio.Task | None = None
    self._utf8_literal = False

  async def run[T](self, phase: SearchPhase, operation: Callable[[], T]) -> T:
    started = time.perf_counter()
    token = _PRIVATE_IMAP_OPERATION.set(True)
    try:
      pending = self._pending = asyncio.create_task(asyncio.to_thread(operation))
      async with asyncio.timeout(IMAP_OPERATION_TIMEOUT):
        return await asyncio.shield(pending)
    finally:
      _PRIVATE_IMAP_OPERATION.reset(token)
      # Retries, both header searches and multiple FETCH batches add up.
      key = f"inkcre.mail.{phase}_ms"
      self.metrics[key] = int(self.metrics.get(key, 0)) + round(
        (time.perf_counter() - started) * 1000
      )

  def connect(self) -> IMAPClient:
    client = IMAPClient(
      self.parameters.host,
      port=self.parameters.port,
      ssl=self.parameters.security == "tls",
      timeout=IMAP_OPERATION_TIMEOUT,  # pyrefly: ignore[bad-argument-type]
    )
    self.client = client
    self._utf8_literal = False
    # IMAPClient enables wire debugging, which includes LOGIN, SEARCH and FETCH data.
    client._imap.debug = 0
    return client

  def login(self, client: IMAPClient) -> None:
    username = _quoted(self.parameters.username).decode()
    _quoted(self.parameters.password)
    try:
      client._imap.login(username, self.parameters.password)
    except imaplib.IMAP4.abort:
      raise
    except imaplib.IMAP4.error as error:
      raise LoginError("IMAP login rejected") from error

  def close(self) -> None:
    pending = self._pending
    if pending is not None and not pending.done():
      # Interrupt an in-flight read without closing its buffered file from this thread.
      if self.client is not None:
        with suppress(OSError):
          self.client.socket().shutdown(socket.SHUT_RDWR)
      pending.add_done_callback(self._close_after_operation)
    else:
      self._close_client()

  def _close_after_operation(self, pending: asyncio.Task) -> None:
    if not pending.cancelled():
      pending.exception()
    self._close_client()

  def _close_client(self) -> None:
    client, self.client = self.client, None
    if client is not None:
      with suppress(OSError):
        client.shutdown()

  def search(self, client: IMAPClient, field: str, query: str) -> set[int]:
    quoted = _quoted(query)
    charset = () if query.isascii() else ("CHARSET", "UTF-8")
    criteria = (*charset, field)
    wire = client._imap

    # IMAPClient rewrites 8-bit bytes as literals. Some servers accept quoted UTF-8
    # but finish the command before sending a literal continuation.
    if not charset or not self._utf8_literal:
      try:
        return _search_uids(wire, *criteria, quoted)
      except imaplib.IMAP4.abort:
        raise
      except imaplib.IMAP4.error:
        if not charset:
          raise

    result = _search_uids(wire, *criteria, literal=query.encode())
    self._utf8_literal = True
    return result


def _search_uids(
  wire: imaplib.IMAP4, *criteria: str | bytes, literal: bytes | None = None
) -> set[int]:
  wire.literal = literal  # pyrefly: ignore[bad-assignment]
  try:
    status, data = wire.uid("SEARCH", *criteria)  # pyrefly: ignore[bad-argument-type]
  except imaplib.IMAP4.abort as error:
    if literal is not None:
      raise LiteralSearchAbort("IMAP literal search aborted") from error
    raise
  if literal is not None and status == "OK" and (not data or data[0] is None):
    raise LiteralSearchAbort("IMAP literal search completed without a SEARCH result")
  if status != "OK" or not data or data[0] is None:
    raise ProtocolError("IMAP server did not return a SEARCH result")
  try:
    return {int(uid) for uid in data[0].split()}
  except ValueError as error:
    raise ProtocolError("Invalid IMAP SEARCH result") from error
