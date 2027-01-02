from __future__ import annotations

import asyncio
import base64
import binascii
import datetime
import email
import email.header
import email.policy
import email.utils
from heapq import nlargest
from itertools import batched
import quopri
import re
import typing
from urllib.parse import urlsplit, urlunsplit

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, LoginError
from imapclient.imapclient import SocketTimeout

from inkcre_core.business.source import (
  SourceHitBuffer,
  SourceSearchError,
  SourceSearchHit,
  SourceSearchPage,
)
from inkcre_core.schemas.pagination import CursorScope, InvalidCursor
from inkcre_core.libs.obsrv.telemetry import operation
from libs.obsrv.main import get_logger

from .live_search import LiteralSearchAbort, LiveSearchSession, MailSearchInput
from .schema import (
  BodyFact,
  CanonicalEmail,
  CanonicalMailbox,
  CanonicalMailingList,
  CanonicalMimePart,
  FlagChangeFact,
  IMAPCheckpoint,
  IMAPParameters,
  MailAccessBinding,
  MailBackfillConfig,
  MailProtocol,
  MailboxExclusionPolicy,
  MailboxChanges,
  MailboxFact,
  MessageContentFact,
  MessageFact,
  MimePartFact,
  ParticipantFact,
  ParticipantRole,
)


_MESSAGE_ID = re.compile(r"<\s*([^<>\s]+)\s*>")
_SPECIAL_USES = frozenset({"\\Sent", "\\Drafts", "\\Junk", "\\Trash", "\\Archive"})


LOGGER = get_logger().getChild(__name__)


class MailAdapterError(RuntimeError):
  """Remote Mail access failed without leaking protocol mechanics upstream."""


class MailDraftTargetError(MailAdapterError):
  """A caller must choose a selectable destination mailbox."""


def _text(value: object) -> str | None:
  if value is None:
    return None
  if isinstance(value, bytes):
    return value.decode("utf-8", errors="replace")
  return str(value)


def _normalized_token(value: object) -> str | None:
  rendered = _text(value)
  return None if rendered is None else rendered.strip()


def _number(value: typing.Any) -> int:
  if isinstance(value, (tuple, list)) and len(value) == 1:
    value = value[0]
  return int(value)


def _normalized_internal_date(value: datetime.date) -> datetime.datetime:
  if not isinstance(value, datetime.datetime):
    return datetime.datetime.combine(value, datetime.time.min, datetime.timezone.utc)
  if value.tzinfo is None:
    local_timezone = datetime.datetime.now().astimezone().tzinfo
    value = value.replace(tzinfo=local_timezone)
  return value.astimezone(datetime.timezone.utc)


def _parameters(value: object) -> dict[str, str]:
  if not isinstance(value, (tuple, list)):
    return {}
  result: dict[str, str] = {}
  iterator = iter(value)
  for key in iterator:
    item = next(iterator, None)
    key_text = _normalized_token(key)
    item_text = _normalized_token(item)
    if key_text and item_text is not None:
      result[key_text.lower()] = item_text
  return result


def decode_part(content: bytes, charset: str | None) -> str:
  try:
    return content.decode(charset or "utf-8", errors="replace")
  except LookupError:
    return content.decode("utf-8", errors="replace")


def _decode_header(value: str | None) -> str | None:
  if value is None:
    return None
  rendered = "".join(
    decode_part(item, charset) if isinstance(item, bytes) else item
    for item, charset in email.header.decode_header(value)
  ).strip()
  return rendered or None


def _message_ids(value: str | None) -> tuple[str, ...]:
  if not value:
    return ()
  return tuple(match.group(1).strip() for match in _MESSAGE_ID.finditer(value))


def _mailing_list(message: email.message.Message) -> CanonicalMailingList | None:
  values = message.get_all("List-ID", [])
  if not values:
    return _beehiiv_publication(message)
  if len(values) != 1:
    return None
  match = re.fullmatch(r"\s*([^<>]*)<([^<>]+)>\s*", str(values[0]))
  if match is None:
    return None
  list_id = re.sub(r"\s+", "", match[2]).lower()
  if len(list_id) > 255 or not re.fullmatch(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)+",
    list_id,
  ):
    return None
  return CanonicalMailingList(
    list_id=list_id, name=_decode_header(match[1].strip().strip('"'))
  )


def _beehiiv_publication(message: email.message.Message) -> CanonicalMailingList | None:
  markers = message.get_all("X-Beehiiv-Type", [])
  identities = message.get_all("X-Newsletter-ID", [])
  if len(markers) != 1 or str(markers[0]).strip().lower() != "newsletter":
    return None
  if len(identities) != 1:
    return None
  identity = str(identities[0]).strip()
  if re.search(r"\s", identity):
    return None
  try:
    url = urlsplit(identity)
    port = url.port
    host = url.hostname
  except ValueError:
    return None
  if (
    url.scheme not in {"https", "http"}
    or not host
    or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
    or url.username is not None
    or url.password is not None
    or url.query
    or url.fragment
  ):
    return None
  authority = host
  if port is not None and (url.scheme, port) not in {("https", 443), ("http", 80)}:
    authority = f"{host}:{port}"
  canonical = urlunsplit((url.scheme, authority, url.path or "/", "", ""))
  return CanonicalMailingList(list_id=f"beehiiv:{canonical}", name=host)


def _canonical_address(address: str) -> str:
  local, separator, domain = address.strip().partition("@")
  if not separator or not local or not domain:
    raise ValueError(f"Invalid email address: {address!r}")
  if domain.startswith("[") and domain.endswith("]"):
    canonical_domain = domain.lower()
  else:
    canonical_domain = domain.encode("idna").decode("ascii").lower()
  return f"{local}@{canonical_domain}"


def _participants(message: email.message.Message) -> tuple[ParticipantFact, ...]:
  result: list[ParticipantFact] = []
  header_roles: tuple[tuple[str, ParticipantRole], ...] = (
    ("From", "from"),
    ("Sender", "sender"),
    ("Reply-To", "reply_to"),
    ("To", "to"),
    ("Cc", "cc"),
    ("Bcc", "bcc"),
  )
  for header, role in header_roles:
    values = message.get_all(header, [])
    for order, (name, address) in enumerate(email.utils.getaddresses(values)):
      if not address:
        continue
      try:
        canonical = _canonical_address(address)
      except ValueError:
        continue
      result.append(
        ParticipantFact(
          role=role,
          order=order,
          address=canonical,
          display_name=_decode_header(name),
        )
      )
  return tuple(result)


def parse_message_headers(
  message: email.message.Message, *, email_id: str | None = None
) -> MessageContentFact:
  message_ids = _message_ids(message.get("Message-ID") or "")
  authored_at = None
  raw_date = message.get("Date") or ""
  if raw_date:
    try:
      authored_at = email.utils.parsedate_to_datetime(raw_date)
    except (TypeError, ValueError, OverflowError):
      pass
  return MessageContentFact(
    root=CanonicalEmail(
      message_id=message_ids[0] if message_ids else None,
      email_id=email_id,
      subject=_decode_header(message.get("Subject") or ""),
      authored_at=authored_at,
    ),
    participants=_participants(message),
    mailing_list=_mailing_list(message),
    in_reply_to=_message_ids(message.get("In-Reply-To") or ""),
    references=_message_ids(message.get("References") or ""),
  )


def decode_transfer(payload: bytes, encoding: str | None) -> bytes:
  normalized = (encoding or "").lower()
  if normalized == "base64":
    try:
      return base64.b64decode(payload, validate=False)
    except binascii.Error:
      return payload
  if normalized == "quoted-printable":
    return quopri.decodestring(payload)
  return payload


def _response_value(response: dict[typing.Any, typing.Any], prefix: bytes):
  for key, value in response.items():
    if isinstance(key, bytes) and key.upper().startswith(prefix):
      return value
  return None


def _parse_uid_set(value: object) -> tuple[int, ...]:
  rendered = (_text(value) or "").strip()
  if rendered.startswith("(") and ")" in rendered:
    rendered = rendered.partition(")")[2].strip()
  result: set[int] = set()
  for item in rendered.split(","):
    start, separator, end = item.strip().partition(":")
    if not start.isdecimal() or (separator and not end.isdecimal()):
      continue
    first = int(start)
    last = int(end) if separator else first
    result.update(range(min(first, last), max(first, last) + 1))
  return tuple(sorted(result))


class _BodyPart(typing.NamedTuple):
  part_id: str
  media_type: typing.Literal["text/plain", "text/html"]
  charset: str | None
  transfer_encoding: str | None
  alternative_groups: tuple[str, ...]


def _walk_body_structure(
  body: object,
  prefix: str = "",
  alternative_groups: tuple[str, ...] = (),
) -> tuple[_BodyPart | MimePartFact, ...]:
  if not isinstance(body, (tuple, list)) or not body:
    return ()

  def field(index: int) -> object:
    return body[index] if index < len(body) else None

  if isinstance(body[0], list):
    if (_text(field(1)) or "").lower() == "alternative":
      alternative_groups = (*alternative_groups, prefix or "root")
    return tuple(
      part
      for index, child in enumerate(body[0], start=1)
      for part in _walk_body_structure(
        child, f"{prefix}.{index}" if prefix else str(index), alternative_groups
      )
    )

  part_id = prefix or "1"
  media_type = (
    f"{(_text(body[0]) or 'application').lower()}/"
    f"{(_text(body[1]) or 'octet-stream').lower()}"
  )
  params = _parameters(field(2))
  encoding = (_text(field(5)) or "").strip().lower() or None
  extension_start = 8 if media_type.startswith("text/") else 7
  raw_disposition = field(extension_start + 1)
  disposition: str | None = None
  disposition_params: dict[str, str] = {}
  if isinstance(raw_disposition, (tuple, list)) and raw_disposition:
    disposition = (_text(raw_disposition[0]) or "").lower() or None
    disposition_params = _parameters(
      raw_disposition[1] if len(raw_disposition) > 1 else None
    )
  filename = _decode_header(disposition_params.get("filename") or params.get("name"))
  charset = params.get("charset")
  if (
    media_type in ("text/plain", "text/html")
    and disposition != "attachment"
    and filename is None
  ):
    return (_BodyPart(part_id, media_type, charset, encoding, alternative_groups),)

  content_id = _normalized_token(field(3)) or None
  if content_id and content_id.startswith("<") and content_id.endswith(">"):
    content_id = content_id[1:-1].strip()
  size = field(6)
  location = field(extension_start + 3)
  metadata = CanonicalMimePart(
    media_type=media_type,
    charset=charset,
    filename=filename,
    content_id=content_id,
    description=_decode_header(_text(field(4))),
    transfer_encoding=encoding,
    encoded_size=size if isinstance(size, int) else None,
    content_location=_normalized_token(location)
    if isinstance(location, (bytes, str))
    else None,
  )
  return (
    MimePartFact(
      part_id=part_id,
      role="attachment" if disposition == "attachment" else "inline",
      metadata=metadata,
    ),
  )


def _capabilities(client: IMAPClient) -> set[str]:
  return {(_text(item) or "").upper() for item in client.capabilities()}


def _message_headers(
  client: IMAPClient, uids: typing.Iterable[int]
) -> typing.Iterator[tuple[int, dict[bytes, typing.Any]]]:
  capabilities = _capabilities(client)
  items = ["BODY.PEEK[HEADER]", "BODYSTRUCTURE", "FLAGS", "INTERNALDATE"]
  if capabilities & {"CONDSTORE", "QRESYNC"}:
    items.append("MODSEQ")
  if "OBJECTID" in capabilities:
    items.append("EMAILID")
  # Limit in-flight header data and ignore unsolicited updates for other UIDs.
  for page in batched(sorted(set(uids)), 32):
    rows = client.fetch(page, items)
    for uid in page:
      if row := rows.get(uid):
        yield uid, row


def _visible_mailboxes(
  folders: typing.Iterable[tuple[tuple[bytes, ...], bytes | None, str]],
  excluded: MailboxExclusionPolicy,
  only_mailbox: str | None,
) -> typing.Iterator[tuple[str, set[str]]]:
  excluded_names = {name.casefold() for name in excluded.names}
  excluded_uses = {"\\noselect", *(name.casefold() for name in excluded.special_uses)}
  for attributes, _delimiter, normalized_name in folders:
    if only_mailbox is not None and not (
      only_mailbox == normalized_name
      or only_mailbox.casefold() == normalized_name.casefold() == "inbox"
    ):
      continue
    if normalized_name.casefold() in excluded_names:
      continue
    rendered_attributes = {
      _text(item) or "" for item in attributes if _text(item) is not None
    }
    if not excluded_uses.isdisjoint(item.casefold() for item in rendered_attributes):
      continue
    yield normalized_name, rendered_attributes


_PREVIEW_FIELDS = "HEADER.FIELDS (SUBJECT FROM)"


def _preview_hit(
  row: dict, locator: dict[str, str | int], fields: list[tuple[str, str]], needle: str
) -> SourceSearchHit | None:
  raw = row.get(f"BODY[{_PREVIEW_FIELDS}]<0>".encode(), b"")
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


class IMAPAdapter:
  """One short-lived, serialized async facade over IMAPClient."""

  def __init__(self, parameters: IMAPParameters, *, timeout_seconds: int | None = None):
    self.parameters = parameters
    self.binding = MailAccessBinding(
      protocol="imap",
      host=parameters.host.strip().lower(),
      port=parameters.port,
      security=parameters.security,
      username=parameters.username,
    )
    self._client: IMAPClient | None = None
    self._qresync_enabled = False
    self._lock = asyncio.Lock()
    self._socket_timeout = SocketTimeout(
      connect=timeout_seconds or 15, read=timeout_seconds or 30
    )

  async def __aenter__(self) -> "IMAPAdapter":
    try:
      await self._run(self._connect)
    except BaseException:
      await self._run(self._disconnect)
      raise
    return self

  async def __aexit__(self, exc_type, exc, traceback) -> None:
    del exc_type, exc, traceback
    await self._run(self._disconnect)

  async def _run(self, function, *args):
    async with self._lock:
      operation = asyncio.create_task(asyncio.to_thread(function, *args))
      cancellation: asyncio.CancelledError | None = None
      while not operation.done():
        try:
          await asyncio.shield(operation)
        except asyncio.CancelledError as error:
          cancellation = error
        except Exception:
          break
      try:
        result = operation.result()
      except Exception as error:
        if cancellation is not None:
          raise cancellation from error
        if isinstance(error, (IMAPClientError, OSError)):
          raise MailAdapterError(str(error)) from error
        raise
      if cancellation is not None:
        raise cancellation
      return result

  def _connect(self) -> None:
    use_tls = self.parameters.security == "tls"
    client = IMAPClient(
      self.parameters.host,
      port=self.parameters.port,
      ssl=use_tls,
      timeout=self._socket_timeout,  # pyrefly: ignore[bad-argument-type]
    )
    try:
      if self.parameters.security == "starttls":
        client.starttls()
      client.login(self.parameters.username, self.parameters.password)
      capabilities = _capabilities(client)
      if {"ENABLE", "QRESYNC"} <= capabilities:
        self._qresync_enabled = b"QRESYNC" in client.enable("QRESYNC")
      self._client = client
    except Exception:
      client.shutdown()
      raise

  def _disconnect(self) -> None:
    client, self._client = self._client, None
    if client is None:
      return
    try:
      client.logout()
    except Exception:
      client.shutdown()

  def _connected(self) -> IMAPClient:
    if self._client is None:
      raise MailAdapterError("Mail adapter is not connected")
    return self._client

  async def discover_mailboxes(
    self,
    excluded: MailboxExclusionPolicy,
  ) -> tuple[MailboxFact, ...]:
    return await self._run(self._discover_mailboxes, excluded)

  def _discover_mailboxes(
    self,
    excluded: MailboxExclusionPolicy,
  ) -> tuple[MailboxFact, ...]:
    client = self._connected()
    capabilities = _capabilities(client)
    discovered: list[MailboxFact] = []
    for normalized_name, rendered_attributes in _visible_mailboxes(
      client.list_folders(), excluded, None
    ):
      selected = client.select_folder(normalized_name, readonly=True)
      uid_validity = _number(selected[b"UIDVALIDITY"])
      mailbox_id = None
      if "OBJECTID" in capabilities:
        try:
          status = client.folder_status(normalized_name, [b"MAILBOXID"])
          mailbox_id = _normalized_token(status.get(b"MAILBOXID"))
          if mailbox_id and mailbox_id.startswith("(") and mailbox_id.endswith(")"):
            mailbox_id = mailbox_id[1:-1]
        except Exception:
          mailbox_id = None
      special_uses = tuple(sorted(rendered_attributes & _SPECIAL_USES))
      discovered.append(
        MailboxFact(
          mailbox=CanonicalMailbox(
            name=normalized_name,
            special_uses=special_uses,
            mailbox_id=mailbox_id,
          ),
          uid_validity=uid_validity,
        )
      )
    return tuple(discovered)

  async def search_mailbox(
    self,
    session: LiveSearchSession,
    source_id: int,
    options: MailSearchInput,
    exclusions: MailboxExclusionPolicy,
  ) -> SourceSearchPage:
    try:
      with operation("mail.search", attributes=session.metrics):
        try:
          return await self._search_mailbox(session, source_id, options, exclusions)
        except (IMAPClientAbortError, OSError) as error:
          # A disconnect can follow a successful login as well as an idle
          # interval. Replay only an authenticated read, once, in the same budget.
          if not session.authenticated or isinstance(error, TimeoutError):
            raise
          session.close()
          session.metrics["reason"] = "read_reconnect"
          return await self._search_mailbox(session, source_id, options, exclusions)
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
    self, session: LiveSearchSession, mailbox: str, exclusions: MailboxExclusionPolicy
  ) -> tuple[IMAPClient, str, int, int]:
    client = await session.authenticated_client()
    folders = await session.run("folders", client.list_folders)
    match = next(_visible_mailboxes(folders, exclusions, mailbox), None)
    if match is None:
      raise SourceSearchError(
        "not_found", "Mailbox is unavailable. Check its name and Source exclusions."
      )
    name, _attributes = match
    try:
      selected = await session.run(
        "select", lambda: client.select_folder(name, readonly=True)
      )
    except IMAPClientError as error:
      if "[NONEXISTENT]" not in str(error).upper():
        raise
      raise SourceSearchError(
        "not_found", "Mailbox no longer exists. Check its name."
      ) from None
    return client, name, _number(selected[b"UIDVALIDITY"]), _number(selected[b"EXISTS"])

  async def _search_mailbox(
    self,
    session: LiveSearchSession,
    source_id: int,
    options: MailSearchInput,
    exclusions: MailboxExclusionPolicy,
  ) -> SourceSearchPage:
    mailbox, query, limit = options.mailbox, options.query, options.limit
    client, name, uid_validity, exists = await self._open_search_mailbox(
      session, mailbox, exclusions
    )

    try:
      candidates = await session.text_candidates(client, name, uid_validity, query, exists)
    except LiteralSearchAbort as error:
      session.metrics["inkcre.mail.fallback"] = "literal_abort"
      LOGGER.info("IMAP TEXT literal failed: %s", type(error).__qualname__)
      session.close()
      client, name, uid_validity, _ = await self._open_search_mailbox(
        session, mailbox, exclusions
      )
      candidates = None
    except IMAPClientAbortError:
      raise
    except IMAPClientError as error:
      session.metrics["inkcre.mail.fallback"] = (
        "qq_combination_rejected" if session.qq_search else "text_rejected"
      )
      LOGGER.info("IMAP content search unavailable: %s", type(error).__qualname__)
      candidates = None

    fields: list[tuple[str, str]] = []
    if candidates is None:
      candidates = set()
      last_error = None
      for field, label in (("SUBJECT", "subject"), ("FROM", "sender")):
        try:
          candidates.update(
            await session.run("headers", lambda: session.search(client, field, query))
          )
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
    elif session.qq_search:
      # QQ can omit known matches even for an untruncated result set.
      mode = "qq_body_subject_sender"
      suffix = " (server search: body, subject, sender)"
    else:
      mode, suffix = "text", ""
    date_only: set[int] = set()
    received = None
    if session.qq_search and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", query):
      try:
        received = datetime.date.fromisoformat(query)
      except ValueError:
        pass
      else:
        try:
          dated = await session.run("headers", lambda: client.search(["ON", received]))
        except IMAPClientAbortError:
          raise
        except IMAPClientError:
          session.metrics["inkcre.mail.fallback"] = "date_rejected"
        else:
          date_only = set(dated) - candidates
          candidates.update(date_only)
          mode += "_or_received"
          suffix += " or received on this date"
    cursor = CursorScope(
      "imap", source_id, self.binding.model_dump(), name, uid_validity, query, mode
    )
    try:
      before = cursor.decode(options.cursor)
    except InvalidCursor as error:
      raise SourceSearchError("invalid_arguments", str(error)) from error
    # The exclusive UID boundary survives deletions and skips new arrivals.
    if before is not None:
      candidates = {uid for uid in candidates if uid < before}
    session.metrics["inkcre.mail.mode"] = mode
    session.metrics["inkcre.mail.candidate_count"] = len(candidates)
    session.metrics["inkcre.mail.limit"] = limit
    session.metrics["inkcre.mail.continuation"] = int(before is not None)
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
      rows = await session.fetch_batch(
        lambda: client.fetch(
          batch, [f"BODY.PEEK[{_PREVIEW_FIELDS}]<0.4096>", "INTERNALDATE"]
        ),
        can_resume=scanned > 0,
      )
      if rows is None:
        break
      for uid in batch:
        row = rows.get(uid)
        if row is not None:
          checked += 1
          locator: dict[str, str | int] = {
            "mailbox": name,
            "uid_validity": uid_validity,
            "uid": uid,
          }
          if uid in date_only:
            stamp = row.get(b"INTERNALDATE")
            hit = (
              _preview_hit(row, locator, [], needle)
              if stamp and stamp.date() == received
              else None
            )
          else:
            hit = _preview_hit(row, locator, fields, needle)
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
    session.metrics["inkcre.mail.checked_count"] = checked
    session.metrics["inkcre.mail.hit_count"] = len(buffer.hits)
    session.metrics["inkcre.mail.has_more"] = int(more)
    return SourceSearchPage(
      hits=tuple(buffer.hits),
      # Paging is independent of provider coverage. Only lost candidates in
      # the examined prefix count against an otherwise complete TEXT search.
      coverage="partial" if mode != "text" or len(buffer.hits) < scanned else "complete",
      scope=scope,
      next_cursor=cursor.encode(window[scanned - 1]) if more else None,
    )

  async def read_ordinary_changes(
    self,
    mailbox: MailboxFact,
    checkpoint: IMAPCheckpoint | None,
    first_horizon: datetime.datetime,
  ) -> MailboxChanges:
    return await self._run(
      self._read_ordinary_changes,
      mailbox,
      checkpoint,
      first_horizon,
    )

  def _read_ordinary_changes(
    self,
    mailbox: MailboxFact,
    checkpoint: IMAPCheckpoint | None,
    first_horizon: datetime.datetime,
  ) -> MailboxChanges:
    client = self._connected()
    selected = client.select_folder(mailbox.mailbox.name, readonly=False)
    uid_validity = _number(selected[b"UIDVALIDITY"])
    highest_modseq = selected.get(b"HIGHESTMODSEQ")
    highest_modseq = _number(highest_modseq) if highest_modseq else None
    if checkpoint is None or checkpoint.uid_validity != uid_validity:
      candidates = client.search(["SINCE", first_horizon.date()])
      message_facts = self._fetch_messages(
        mailbox.mailbox.name,
        uid_validity,
        candidates,
        since=first_horizon,
      )
      selected_frontier = max(0, _number(selected.get(b"UIDNEXT", 1)) - 1)
      last_uid = max((selected_frontier, *candidates))
      return MailboxChanges(
        messages=message_facts,
        next_checkpoint=IMAPCheckpoint(
          uid_validity=uid_validity,
          last_uid=last_uid,
          highest_modseq=highest_modseq,
        ),
      )

    removed_uids: tuple[int, ...] = ()
    if self._qresync_enabled and checkpoint.highest_modseq is not None:
      selected, removed_uids = self._select_qresync(
        mailbox.mailbox.name,
        checkpoint,
      )
      highest_modseq = selected.get(b"HIGHESTMODSEQ")
      highest_modseq = _number(highest_modseq) if highest_modseq else None

    new_uids = [
      uid
      for uid in client.search(["UID", f"{checkpoint.last_uid + 1}:*"])
      if uid > checkpoint.last_uid
    ]
    messages = self._fetch_messages(
      mailbox.mailbox.name,
      uid_validity,
      new_uids,
    )
    flag_changes: list[FlagChangeFact] = []
    if checkpoint.highest_modseq is not None and highest_modseq is not None:
      try:
        changed = client.fetch(
          "1:*",
          ["FLAGS", "MODSEQ"],
          modifiers=["CHANGEDSINCE", str(checkpoint.highest_modseq)],
        )
      except Exception:
        changed = {}
      new_uid_set = set(new_uids)
      for uid, response in changed.items():
        if int(uid) in new_uid_set:
          continue
        flags = tuple(
          flag
          for value in response.get(b"FLAGS", ())
          if (flag := _text(value)) and flag.casefold() != "\\recent"
        )
        modseq = response.get(b"MODSEQ")
        if isinstance(modseq, (tuple, list)) and modseq:
          modseq = modseq[0]
        flag_changes.append(
          FlagChangeFact(
            uid=int(uid),
            uid_validity=uid_validity,
            flags=flags,
            modseq=int(modseq) if modseq else None,
          )
        )
    return MailboxChanges(
      messages=messages,
      flag_changes=tuple(flag_changes),
      removed_uids=removed_uids,
      next_checkpoint=IMAPCheckpoint(
        uid_validity=uid_validity,
        last_uid=max((checkpoint.last_uid, *new_uids)),
        highest_modseq=highest_modseq,
      ),
    )

  def _select_qresync(
    self,
    mailbox_name: str,
    checkpoint: IMAPCheckpoint,
  ) -> tuple[dict[bytes, typing.Any], tuple[int, ...]]:
    client = self._connected()
    known_uids = f" 1:{checkpoint.last_uid}" if checkpoint.last_uid else ""
    modifier = (
      f"(QRESYNC ({checkpoint.uid_validity} {checkpoint.highest_modseq}{known_uids}))"
    ).encode("ascii")
    imap = client._imap
    imap.untagged_responses = {}
    imap.is_readonly = False
    response_type, response = client._raw_command(
      b"SELECT",
      [client._normalise_folder(mailbox_name), modifier],
      uid=False,
    )
    if response_type != "OK":
      imap.state = "AUTH"
    client._checkok("SELECT", response_type, response)
    imap.state = "SELECTED"
    vanished = tuple(
      uid
      for value in imap.untagged_responses.get("VANISHED", ())
      for uid in _parse_uid_set(value)
    )
    selected = client._process_select_response(imap.untagged_responses)
    return selected, vanished

  async def read_backfill(
    self,
    mailbox: MailboxFact,
    interval: MailBackfillConfig,
  ) -> tuple[MessageFact, ...]:
    return await self._run(self._read_backfill, mailbox, interval)

  def _read_backfill(
    self,
    mailbox: MailboxFact,
    interval: MailBackfillConfig,
  ) -> tuple[MessageFact, ...]:
    client = self._connected()
    selected = client.select_folder(mailbox.mailbox.name, readonly=False)
    uid_validity = _number(selected[b"UIDVALIDITY"])
    criteria: list[typing.Any] = ["SINCE", interval.since]
    if interval.before is not None:
      criteria.extend(["BEFORE", interval.before])
    return self._fetch_messages(
      mailbox.mailbox.name,
      uid_validity,
      client.search(criteria),
      since=interval.since,
      before=interval.before,
    )

  def _fetch_messages(
    self,
    mailbox_name: str,
    uid_validity: int,
    uids: typing.Iterable[int],
    *,
    since: datetime.datetime | datetime.date | None = None,
    before: datetime.datetime | datetime.date | None = None,
  ) -> tuple[MessageFact, ...]:
    client = self._connected()
    result: list[MessageFact] = []
    start = _normalized_internal_date(since) if since is not None else None
    end = _normalized_internal_date(before) if before is not None else None
    for uid, fetched in _message_headers(client, uids):
      internal_date = fetched.get(b"INTERNALDATE")
      if internal_date is not None:
        internal_date = _normalized_internal_date(internal_date)
        if (start is not None and internal_date < start) or (
          end is not None and internal_date >= end
        ):
          continue
      header_bytes = _response_value(fetched, b"BODY[HEADER]") or b""
      message = email.message_from_bytes(header_bytes, policy=email.policy.default)
      bodies: list[BodyFact] = []
      mime_parts: list[MimePartFact] = []
      for part in _walk_body_structure(fetched.get(b"BODYSTRUCTURE")):
        if isinstance(part, MimePartFact):
          mime_parts.append(part)
          continue
        response = client.fetch([uid], [f"BODY.PEEK[{part.part_id}]"]).get(uid, {})
        payload = _response_value(response, f"BODY[{part.part_id}]".encode())
        if isinstance(payload, bytes):
          bodies.append(
            BodyFact(
              part_id=part.part_id,
              media_type=part.media_type,
              content=decode_part(
                decode_transfer(payload, part.transfer_encoding), part.charset
              ),
              alternative_groups=part.alternative_groups,
            )
          )
      flags = tuple(
        flag
        for value in fetched.get(b"FLAGS", ())
        if (flag := _text(value)) and flag.casefold() != "\\recent"
      )
      modseq = fetched.get(b"MODSEQ")
      if isinstance(modseq, (tuple, list)) and modseq:
        modseq = modseq[0]
      headers = parse_message_headers(
        message, email_id=_normalized_token(fetched.get(b"EMAILID"))
      )
      result.append(
        MessageFact(
          uid=uid,
          uid_validity=uid_validity,
          internal_date=internal_date,
          root=headers.root,
          participants=headers.participants,
          mailing_list=headers.mailing_list,
          bodies=tuple(bodies),
          mime_parts=tuple(mime_parts),
          in_reply_to=headers.in_reply_to,
          references=headers.references,
          flags=flags,
          modseq=int(modseq) if modseq else None,
        )
      )
    return tuple(result)

  async def fetch_reply_headers(
    self, mailbox_name: str, uid_validity: int, uid: int
  ) -> bytes:
    return await self._run(self._fetch_reply_headers, mailbox_name, uid_validity, uid)

  def _fetch_reply_headers(self, mailbox_name: str, uid_validity: int, uid: int) -> bytes:
    client = self._connected()
    selected = client.select_folder(mailbox_name, readonly=True)
    if (
      selected.get(b"UIDVALIDITY") is None
      or _number(selected[b"UIDVALIDITY"]) != uid_validity
    ):
      raise MailAdapterError("Original email mailbox UIDVALIDITY changed")
    response = client.fetch([uid], ["BODY.PEEK[HEADER]"]).get(uid, {})
    payload = _response_value(response, b"BODY[HEADER]")
    if not isinstance(payload, bytes):
      raise MailAdapterError("Original email is unavailable")
    return payload

  async def append_draft(
    self, mailbox: str | None, message_id: str, message: bytes
  ) -> tuple[str, bool]:
    return await self._run(self._append_draft, mailbox, message_id, message)

  def _append_draft(
    self, mailbox: str | None, message_id: str, message: bytes
  ) -> tuple[str, bool]:
    client = self._connected()
    candidates = []
    for flags, _delimiter, name in client.list_folders():
      uses = {(_text(flag) or "").casefold() for flag in flags}
      if "\\noselect" in uses:
        continue
      if (mailbox is None and "\\drafts" in uses) or (mailbox == name):
        candidates.append(name)
    if len(candidates) != 1:
      raise MailDraftTargetError("Choose one existing Drafts mailbox by its exact name")
    destination = candidates[0]
    client.select_folder(destination, readonly=True)
    # A response can be lost after APPEND succeeds. Retry the same prepared
    # Message-ID only, checking for the exact header in the destination first.
    uids = client.search(["HEADER", "Message-ID", message_id])
    headers = client.fetch(uids, ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"])
    for uid in uids:
      raw = _response_value(headers.get(uid, {}), b"BODY[HEADER.FIELDS")
      if not isinstance(raw, bytes):
        raise MailAdapterError("Unable to verify an existing draft candidate")
      parsed = email.message_from_bytes(raw, policy=email.policy.default)
      if str(parsed.get("Message-ID", "")).strip() == message_id:
        return destination, True
    client.append(destination, message, flags=(b"\\Draft",))
    return destination, False

  async def mark_seen(self, mailbox_name: str, uid: int) -> None:
    await self._run(self._mark_seen, mailbox_name, uid)

  def _mark_seen(self, mailbox_name: str, uid: int) -> None:
    client = self._connected()
    client.select_folder(mailbox_name, readonly=False)
    client.add_flags([uid], [b"\\Seen"], silent=True)

  async def fetch_part(
    self, mailbox_name: str, uid_validity: int, uid: int, part_id: str
  ) -> bytes:
    return await self._run(self._fetch_part, mailbox_name, uid_validity, uid, part_id)

  def _fetch_part(
    self, mailbox_name: str, uid_validity: int, uid: int, part_id: str
  ) -> bytes:
    client = self._connected()
    selected = client.select_folder(mailbox_name, readonly=True)
    if (
      selected.get(b"UIDVALIDITY") is None
      or _number(selected[b"UIDVALIDITY"]) != uid_validity
    ):
      raise MailAdapterError("MIME part mailbox UIDVALIDITY changed")
    response = client.fetch([uid], [f"BODY.PEEK[{part_id}]"]).get(uid, {})
    payload = _response_value(response, f"BODY[{part_id}]".encode())
    if not isinstance(payload, bytes):
      raise MailAdapterError(f"MIME part {part_id!r} is unavailable")
    return payload


def create_mail_adapter(
  protocol: MailProtocol,
  parameters: IMAPParameters,
  *,
  timeout_seconds: int | None = None,
) -> IMAPAdapter:
  """Construct the shallow adapter selected by a public protocol value."""
  if protocol != "imap":  # pragma: no cover - closed Literal today
    raise ValueError(f"Unsupported Mail protocol: {protocol}")
  return IMAPAdapter(parameters, timeout_seconds=timeout_seconds)
