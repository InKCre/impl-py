"""Exclusive IMAP sessions for read-only, interactive searches."""

import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from contextvars import Context, ContextVar
import email
import email.policy
from heapq import nlargest
from itertools import batched
import imaplib
import logging
import re
import socket
import time
from typing import Annotated, Literal
from secrets import choice, token_hex
from string import ascii_letters, digits

from imapclient import IMAPClient
from imapclient.exceptions import (
  IMAPClientAbortError,
  IMAPClientError,
  LoginError,
  ProtocolError,
)
import pydantic

from inkcre_core.schemas.pagination import CursorScope, InvalidCursor, SearchCursor

from inkcre_core.business.source import (
  SourceHitBuffer,
  SourceSearchError,
  SourceSearchHit,
  SourceSearchPage,
  SourceTextSearchInput,
)
from inkcre_core.libs.obsrv.telemetry import operation

from .adapter import (
  LOGGER,
  access_binding,
  _number,
  _normalized_internal_date,
  _visible_mailboxes,
)
from .schema import IMAPParameters, MailboxExclusionPolicy


IMAP_OPERATION_TIMEOUT = 4
MAIL_SEARCH_TIMEOUT = 10
IDLE_SECONDS = 60
SESSION_LIFETIME = 300
MAX_IDLE_SESSIONS = 8
MAX_PROBE_SHAPES = 8
_SEARCH_FIELDS = {"SUBJECT": "subject", "FROM": "sender"}
_HEADERS = f"HEADER.FIELDS ({' '.join(_SEARCH_FIELDS)})"
_PRIVATE_IMAP_OPERATION = ContextVar("private_imap_operation", default=False)

# The library's diagnostics can include the host and protocol contents.
logging.getLogger("imapclient.imapclient").addFilter(
  lambda _: not _PRIVATE_IMAP_OPERATION.get()
)


class LiteralSearchAbort(imaplib.IMAP4.abort):
  """The UTF-8 literal retry lost its connection or continuation."""


class MailSearchInput(SourceTextSearchInput):
  query: Annotated[
    str,
    pydantic.StringConstraints(
      strip_whitespace=True, min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
  ]
  mailbox: str = pydantic.Field(default="INBOX", min_length=1, max_length=512)
  cursor: SearchCursor | None = None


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


def _preview_hit(
  row: dict, locator: dict[str, str | int], fields: list[tuple[str, str]], needle: str
) -> SourceSearchHit | None:
  raw = row.get(f"BODY[{_HEADERS}]<0>".encode(), b"")
  message = email.message_from_bytes(raw or b"", policy=email.policy.default)
  if fields and not any(
    needle in str(message.get(field) or "").casefold() for field, _ in fields
  ):
    return None
  internal_date = row.get(b"INTERNALDATE")
  return SourceSearchHit(
    locator=locator,
    label=str(message.get("Subject") or "")[:512] or None,
    excerpt=str(message.get("From") or "")[:512] or None,
    timestamp=_normalized_internal_date(internal_date) if internal_date else None,
  )


class LiveSearchSession:
  def __init__(self, parameters: IMAPParameters):
    self.parameters = parameters
    self.qq_search = parameters.host.lower().removesuffix(".") == "imap.qq.com"
    self.expires_at = asyncio.get_running_loop().time() + SESSION_LIFETIME
    self._mailbox: tuple[str, int] | None = None
    self._text_supported: dict[bytes, bool] = {}
    self.metrics: dict[str, str | int] = {}
    self.client: IMAPClient | None = None
    self.authenticated = False
    self.deadline: float | None = None
    self._pending: asyncio.Task | None = None
    self._utf8_literal = False

  async def run[T, **P](
    self, phase: SearchPhase, task: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
  ) -> T:
    started = time.perf_counter()
    token = _PRIVATE_IMAP_OPERATION.set(True)
    try:
      pending = self._pending = asyncio.create_task(
        asyncio.to_thread(task, *args, **kwargs)
      )
      async with asyncio.timeout(IMAP_OPERATION_TIMEOUT):
        return await asyncio.shield(pending)
    finally:
      _PRIVATE_IMAP_OPERATION.reset(token)
      if self._pending is not None and self._pending.done():
        self._pending = None
      # Retries, both header searches and multiple FETCH batches add up.
      key = f"inkcre.mail.{phase}_ms"
      self.metrics[key] = int(self.metrics.get(key, 0)) + round(
        (time.perf_counter() - started) * 1000
      )

  async def fetch_batch[T](
    self, operation: Callable[[], T], *, can_resume: bool
  ) -> T | None:
    """Return None to end a resumable page before an unfinished batch."""
    if (
      can_resume
      and self.deadline is not None
      and asyncio.get_running_loop().time() + IMAP_OPERATION_TIMEOUT >= self.deadline
    ):
      self.metrics["reason"] = "fetch_budget"
      return None
    try:
      return await self.run("fetch", operation)
    except (IMAPClientAbortError, OSError) as error:
      if not can_resume:
        raise
      self.close()
      self.metrics["reason"] = (
        "fetch_timeout" if isinstance(error, TimeoutError) else "fetch_disconnect"
      )
      return None

  async def authenticated_client(self) -> IMAPClient:
    if self.client is not None:
      return self.client
    client = await self.run("connect", self._connect)
    if self.parameters.security == "starttls":
      await self.run("connect", client.starttls)
    await self.run("login", self._login, client)
    self.authenticated = True
    return client

  def _connect(self) -> IMAPClient:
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

  def _login(self, client: IMAPClient) -> None:
    username = _quoted(self.parameters.username).decode()
    _quoted(self.parameters.password)
    try:
      client._imap.login(username, self.parameters.password)
    except imaplib.IMAP4.abort:
      raise
    except imaplib.IMAP4.error as error:
      raise LoginError("IMAP login rejected") from error

  def close(self) -> None:
    self.authenticated = False
    self._text_supported.clear()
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

  async def search_mailbox(
    self,
    source_id: int,
    options: MailSearchInput,
    exclusions: MailboxExclusionPolicy,
  ) -> SourceSearchPage:
    try:
      with operation("mail.search", attributes=self.metrics):
        try:
          return await self._search_mailbox(source_id, options, exclusions)
        except (IMAPClientAbortError, OSError) as error:
          # A disconnect can follow a successful login as well as an idle
          # interval. Replay only an authenticated read, once, in the same budget.
          if not self.authenticated or isinstance(error, TimeoutError):
            raise
          self.close()
          self.metrics["reason"] = "read_reconnect"
          return await self._search_mailbox(source_id, options, exclusions)
    except Exception as error:
      if isinstance(error, SourceSearchError):
        LOGGER.warning("IMAP search failed: %s (%s)", type(error).__qualname__, error.code)
        raise
      if isinstance(error, TimeoutError):
        code, message = "timeout", "IMAP search timed out. Retry or check server latency."
      elif isinstance(error, LoginError):
        code, message = (
          "authentication_failed",
          "IMAP login rejected. Check the account and app password.",
        )
      elif isinstance(error, IMAPClientError):
        code, message = (
          "unsupported_protocol",
          "IMAP search command failed. Check the server's IMAP and UTF-8 support.",
        )
      else:
        code, message = (
          "unavailable",
          "IMAP search unavailable. Check the connection and Source settings.",
        )
      LOGGER.warning("IMAP search failed: %s (%s)", type(error).__qualname__, code)
      raise SourceSearchError(code, message) from None

  async def _open_search_mailbox(
    self, mailbox: str, exclusions: MailboxExclusionPolicy
  ) -> tuple[IMAPClient, str, int, int]:
    client = await self.authenticated_client()
    folders = await self.run("folders", client.list_folders)
    match = next(_visible_mailboxes(folders, exclusions, mailbox), None)
    if match is None:
      raise SourceSearchError(
        "not_found", "Mailbox is unavailable. Check its name and Source exclusions."
      )
    name, _attributes = match
    try:
      selected = await self.run("select", client.select_folder, name, readonly=True)
    except IMAPClientError as error:
      if "[NONEXISTENT]" not in str(error).upper():
        raise
      raise SourceSearchError(
        "not_found", "Mailbox no longer exists. Check its name."
      ) from None
    return client, name, _number(selected[b"UIDVALIDITY"]), _number(selected[b"EXISTS"])

  async def _search_mailbox(
    self,
    source_id: int,
    options: MailSearchInput,
    exclusions: MailboxExclusionPolicy,
  ) -> SourceSearchPage:
    mailbox, query, limit = options.mailbox, options.query, options.limit
    client, name, uid_validity, exists = await self._open_search_mailbox(
      mailbox, exclusions
    )

    try:
      candidates = await self.text_candidates(client, name, uid_validity, query, exists)
    except LiteralSearchAbort as error:
      self.metrics["inkcre.mail.fallback"] = "literal_abort"
      LOGGER.info("IMAP TEXT literal failed: %s", type(error).__qualname__)
      self.close()
      client, name, uid_validity, _ = await self._open_search_mailbox(mailbox, exclusions)
      candidates = None
    except IMAPClientAbortError:
      raise
    except IMAPClientError as error:
      self.metrics["inkcre.mail.fallback"] = (
        "qq_combination_rejected" if self.qq_search else "text_rejected"
      )
      LOGGER.info("IMAP content search unavailable: %s", type(error).__qualname__)
      candidates = None

    fields: list[tuple[str, str]] = []
    if candidates is None:
      candidates = set()
      last_error = None
      for field, label in _SEARCH_FIELDS.items():
        try:
          candidates.update(await self.run("headers", self.search, client, field, query))
        except IMAPClientAbortError:
          raise
        except IMAPClientError as error:
          LOGGER.info("IMAP header search unavailable: %s", type(error).__qualname__)
          last_error = error
        else:
          fields.append((field, label))
      if not fields and last_error is not None:
        raise last_error

    if fields:
      mode = "_".join(label for _, label in fields)
      labels = " and ".join(label for _, label in fields)
      suffix = f" ({labels} only)"
    elif self.qq_search:
      # QQ can omit known matches even for an untruncated result set.
      mode = "qq_body_subject_sender"
      suffix = " (server search: body, subject, sender)"
    else:
      mode, suffix = "text", ""
    cursor = CursorScope(
      "imap",
      source_id,
      access_binding(self.parameters).model_dump(),
      name,
      uid_validity,
      query,
      mode,
    )
    try:
      before = cursor.decode(options.cursor)
    except InvalidCursor as error:
      raise SourceSearchError("invalid_arguments", str(error)) from error
    # The exclusive UID boundary survives deletions and skips new arrivals.
    if before is not None:
      candidates = {uid for uid in candidates if uid < before}
    self.metrics["inkcre.mail.mode"] = mode
    self.metrics["inkcre.mail.candidate_count"] = len(candidates)
    self.metrics["inkcre.mail.limit"] = limit
    self.metrics["inkcre.mail.continuation"] = int(before is not None)
    scope = name[: 512 - len(suffix)] + suffix
    buffer = SourceHitBuffer(scope, cursor_reserve=cursor.encode(1))
    batch_size = 20
    budget = max(limit, 3 * batch_size) if fields else limit
    window = nlargest(budget, candidates)
    client.normalise_times = False
    needle = query.casefold()
    scanned = 0
    checked = 0
    for batch in batched(window, batch_size):
      rows = await self.fetch_batch(
        lambda: client.fetch(batch, [f"BODY.PEEK[{_HEADERS}]<0.4096>", "INTERNALDATE"]),
        can_resume=scanned > 0,
      )
      if rows is None:
        break
      for uid in batch:
        row = rows.get(uid)
        if row is not None:
          checked += 1
          hit = _preview_hit(
            row, {"mailbox": name, "uid_validity": uid_validity, "uid": uid}, fields, needle
          )
          if hit is not None and not buffer.append(hit):
            # This hit belongs to the next page, even though it was fetched.
            break
        scanned += 1
        if len(buffer.hits) == limit:
          break
      else:
        continue
      break

    # A header scan may use up its budget without a single verified match.
    more = scanned < len(candidates)
    self.metrics["inkcre.mail.checked_count"] = checked
    self.metrics["inkcre.mail.hit_count"] = len(buffer.hits)
    self.metrics["inkcre.mail.has_more"] = int(more)
    return SourceSearchPage(
      hits=tuple(buffer.hits),
      # Paging is independent of provider coverage. Only lost candidates in
      # the examined prefix count against an otherwise complete TEXT search.
      coverage="partial" if mode != "text" or len(buffer.hits) < scanned else "complete",
      scope=scope,
      next_cursor=cursor.encode(window[scanned - 1]) if more else None,
    )

  async def text_candidates(
    self, client: IMAPClient, mailbox: str, uid_validity: int, query: str, exists: int
  ) -> set[int] | None:
    """None selects header verification. Never cache a search result or a query."""
    if self._mailbox != (mailbox, uid_validity):
      self._mailbox = (mailbox, uid_validity)
      self._text_supported.clear()

    # Mirror search_probe: some servers ignore only particular UTF-8/space shapes.
    shape = bytes(0 if char.isspace() else len(char.encode()) for char in query)
    supported = self._text_supported.get(shape)
    if supported is False:
      self.metrics["inkcre.mail.fallback"] = "cached_probe_match"
      return None

    candidates = await self.run("text", self.search, client, "TEXT", query)
    self.metrics["inkcre.mail.text_count"] = len(candidates)
    if not candidates or (supported and len(candidates) < exists):
      return candidates

    if self.qq_search and len(candidates) < exists:
      # Short probes like 校验 occur in real QQ mail. Keep the wire charset
      # but use a nonce. An all-mail result still needs a same-shape control.
      control = token_hex(12) if query.isascii() else "测" + token_hex(12)
    else:
      control = search_probe(query)
    probe = await self.run("probe", self.search, client, "TEXT", control)
    self.metrics["inkcre.mail.probe_count"] = len(probe)
    # A random word can genuinely match. Only remember a failure when both
    # searches returned the entire mailbox. Recheck a sudden all-mail match.
    if not probe or (probe == candidates and len(probe) == exists):
      self._text_supported[shape] = not probe
      if len(self._text_supported) > MAX_PROBE_SHAPES:
        self._text_supported.pop(next(iter(self._text_supported)))
    else:
      self._text_supported.pop(shape, None)
    if probe:
      self.metrics["inkcre.mail.fallback"] = "probe_matched"
      return None
    return candidates

  def search(self, client: IMAPClient, field: str, query: str) -> set[int]:
    quoted = _quoted(query)
    charset = () if query.isascii() else ("CHARSET", "UTF-8")
    wire = client._imap

    if field == "TEXT" and self.qq_search:
      # QQ ignores TEXT but supports this union in one round trip. Use it for
      # both queries and probes. A single trailing literal cannot encode all
      # three operands, so rejection goes directly to verified header search.
      return _search_uids(
        wire, *charset, "OR", "BODY", quoted, "OR", "SUBJECT", quoted, "FROM", quoted
      )

    criteria = (*charset, field)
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


class SearchSessions:
  """One idle connection per Source. A checkout removes it before any await."""

  def __init__(self) -> None:
    self._idle: dict[int, tuple[LiveSearchSession, asyncio.TimerHandle]] = {}
    self._closed = False

  def _discard(self, source_id: int) -> None:
    session, timer = self._idle.pop(source_id)
    timer.cancel()
    session.close()

  def close(self) -> None:
    self._closed = True
    for source_id in list(self._idle):
      self._discard(source_id)

  def take(self, source_id: int, parameters: IMAPParameters) -> LiveSearchSession:
    idle = self._idle.pop(source_id, None)
    if idle is not None:
      session, timer = idle
      timer.cancel()
      if (
        session.parameters == parameters
        and asyncio.get_running_loop().time() < timer.when()
      ):
        session.metrics = {}
        return session
      session.close()
    return LiveSearchSession(parameters)

  def put(self, source_id: int, session: LiveSearchSession) -> None:
    loop = asyncio.get_running_loop()
    now = loop.time()
    if self._closed or source_id in self._idle or session.expires_at <= now:
      session.close()
      return
    if len(self._idle) >= MAX_IDLE_SESSIONS:
      self._discard(next(iter(self._idle)))
    # Do not retain the calling request's ContextVars until the timer fires.
    timer = loop.call_at(
      min(now + IDLE_SECONDS, session.expires_at),
      self._discard,
      source_id,
      context=Context(),
    )
    self._idle[source_id] = session, timer


@contextmanager
def search_session(
  pool: SearchSessions | None,
  source_id: int,
  parameters: IMAPParameters,
  *,
  deadline: float | None,
) -> Generator[LiveSearchSession, None, None]:
  # Only an active Extension can own a session beyond this request.
  session = pool.take(source_id, parameters) if pool else LiveSearchSession(parameters)
  session.deadline = deadline
  try:
    yield session
  except BaseException:
    session.close()
    raise
  if not session.authenticated:
    # A page can still be returned after discarding an interrupted connection.
    return
  if pool is None:
    session.close()
  else:
    pool.put(source_id, session)
