from __future__ import annotations

import asyncio
import base64
from collections import defaultdict
import binascii
import datetime
import email
import email.header
from email.headerregistry import DateHeader
import email.policy
import email.utils
from functools import wraps
from itertools import batched
import quopri
import re
import typing
from urllib.parse import urlsplit, urlunsplit

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError
from imapclient.imapclient import SocketTimeout

from libs.obsrv.main import get_logger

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
  MessageFact,
  MimePartFact,
  ParticipantFact,
  PARTICIPANT_ROLES,
)


_MESSAGE_ID = re.compile(r"<\s*([^<>\s]+)\s*>")
_SPECIAL_USES = frozenset({"\\Sent", "\\Drafts", "\\Junk", "\\Trash", "\\Archive"})


LOGGER = get_logger().getChild(__name__)


class MailAdapterError(RuntimeError):
  """Remote Mail access failed without leaking protocol mechanics upstream."""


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
  # IMAP encodes parameters as alternating keys and values.
  tokens = map(_normalized_token, value)
  return {
    key.lower(): item
    for key, item in zip(tokens, tokens, strict=False)
    if key and item is not None
  }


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
  return tuple(_MESSAGE_ID.findall(value or ""))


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
  if (
    len(markers) != 1
    or len(identities) != 1
    or str(markers[0]).strip().lower() != "newsletter"
  ):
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


def _participants(message: email.message.Message) -> typing.Iterator[ParticipantFact]:
  for role in PARTICIPANT_ROLES:
    values = message.get_all(role.replace("_", "-"), [])
    for order, (name, address) in enumerate(email.utils.getaddresses(values)):
      local, _, domain = address.strip().partition("@")
      if not local or not domain:
        continue
      if not (domain.startswith("[") and domain.endswith("]")):
        try:
          domain = domain.encode("idna").decode("ascii")
        except UnicodeError:
          continue
      yield ParticipantFact(
        role=role,
        order=order,
        address=f"{local}@{domain.lower()}",
        display_name=_decode_header(name),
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


# Bound the wire data IMAPClient buffers before it can return individual literals.
_BODY_BATCH_BYTES = 256 * 1024


class _BodyPart(typing.NamedTuple):
  part_id: str
  media_type: typing.Literal["text/plain", "text/html"]
  charset: str | None
  transfer_encoding: str | None
  alternative_groups: tuple[str, ...]
  encoded_size: int | None


def _walk_body_structure(
  body: object,
  prefix: str = "",
  alternative_groups: tuple[str, ...] = (),
) -> typing.Iterator[_BodyPart | MimePartFact]:
  if not isinstance(body, (tuple, list)) or not body:
    return

  def field(index: int) -> object:
    return body[index] if index < len(body) else None

  if isinstance(body[0], list):
    if (_text(field(1)) or "").lower() == "alternative":
      alternative_groups = (*alternative_groups, prefix or "root")
    for index, child in enumerate(body[0], start=1):
      yield from _walk_body_structure(
        child, f"{prefix}.{index}" if prefix else str(index), alternative_groups
      )
    return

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
  match raw_disposition:
    case [kind, *info]:
      disposition = (_text(kind) or "").lower() or None
      if info:
        disposition_params = _parameters(info[0])
  filename = _decode_header(disposition_params.get("filename") or params.get("name"))
  charset = params.get("charset")
  size = field(6)
  encoded_size = size if isinstance(size, int) else None
  if (
    media_type in ("text/plain", "text/html")
    and disposition != "attachment"
    and filename is None
  ):
    yield _BodyPart(
      part_id, media_type, charset, encoding, alternative_groups, encoded_size
    )
    return

  content_id = _normalized_token(field(3)) or None
  if content_id and content_id.startswith("<") and content_id.endswith(">"):
    content_id = content_id[1:-1].strip()
  location = field(extension_start + 3)
  metadata = CanonicalMimePart(
    media_type=media_type,
    charset=charset,
    filename=filename,
    content_id=content_id,
    description=_decode_header(_text(field(4))),
    transfer_encoding=encoding,
    encoded_size=encoded_size,
    content_location=_normalized_token(location)
    if isinstance(location, (bytes, str))
    else None,
  )
  yield MimePartFact(
    part_id=part_id,
    role="attachment" if disposition == "attachment" else "inline",
    metadata=metadata,
  )


def _capabilities(client: IMAPClient) -> set[str]:
  return {(_text(item) or "").upper() for item in client.capabilities()}


def _highest_modseq(selected: typing.Mapping[bytes, object]) -> int | None:
  value = selected.get(b"HIGHESTMODSEQ")
  return _number(value) if value else None


def _message_flags(row: dict[bytes, typing.Any]) -> tuple[tuple[str, ...], int | None]:
  flags = tuple(
    flag
    for value in row.get(b"FLAGS", ())
    if (flag := _text(value)) and flag.casefold() != "\\recent"
  )
  modseq = row.get(b"MODSEQ")
  if isinstance(modseq, (tuple, list)) and modseq:
    modseq = modseq[0]
  return flags, int(modseq) if modseq else None


def _fetch_bodies(
  client: IMAPClient, parts: dict[int, tuple[_BodyPart | MimePartFact, ...]]
) -> dict[tuple[int, str], BodyFact]:
  # A section can be a body on one message and an attachment on another.
  requests: dict[str, dict[int, _BodyPart]] = defaultdict(dict)
  for uid, sections in parts.items():
    for part in sections:
      if isinstance(part, _BodyPart):
        requests[part.part_id][uid] = part
  bodies = {}
  for section, group in requests.items():
    largest = max(p.encoded_size or _BODY_BATCH_BYTES for p in group.values())
    for ids in batched(group, max(1, _BODY_BATCH_BYTES // largest)):
      rows = client.fetch(ids, [f"BODY.PEEK[{section}]"])
      for uid in ids:
        payload = _response_value(rows.get(uid, {}), f"BODY[{section}]".encode())
        if isinstance(payload, bytes):
          part = group[uid]
          bodies[uid, section] = BodyFact(
            part_id=section,
            media_type=part.media_type,
            content=decode_part(
              decode_transfer(payload, part.transfer_encoding), part.charset
            ),
            alternative_groups=part.alternative_groups,
          )
  return bodies


type _Header = dict[bytes, typing.Any]


def _message_headers(
  client: IMAPClient,
  uids: typing.Iterable[int],
  start: datetime.datetime | None,
  end: datetime.datetime | None,
) -> typing.Iterator[tuple[int, _Header, datetime.datetime | None]]:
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
      if not (row := rows.get(uid)):
        continue
      date = row.get(b"INTERNALDATE")
      if date is not None:
        date = _normalized_internal_date(date)
        if (start is not None and date < start) or (end is not None and date >= end):
          continue
      yield uid, row, date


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
      value for item in attributes if (value := _text(item)) is not None
    }
    if not excluded_uses.isdisjoint(item.casefold() for item in rendered_attributes):
      continue
    yield normalized_name, rendered_attributes


def _serialized[T, **P](
  function: typing.Callable[typing.Concatenate[IMAPAdapter, P], T],
) -> typing.Callable[
  typing.Concatenate[IMAPAdapter, P], typing.Coroutine[object, object, T]
]:
  """Never hand off the IMAP socket until its blocking operation has stopped."""

  @wraps(function)
  async def run(self: IMAPAdapter, /, *args: P.args, **kwargs: P.kwargs) -> T:
    async with self._lock:
      operation = asyncio.create_task(asyncio.to_thread(function, self, *args, **kwargs))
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

  return run


def access_binding(parameters: IMAPParameters) -> MailAccessBinding:
  return MailAccessBinding(
    protocol="imap",
    host=parameters.host.strip().lower(),
    port=parameters.port,
    security=parameters.security,
    username=parameters.username,
  )


class IMAPAdapter:
  """One short-lived, serialized async facade over IMAPClient."""

  def __init__(self, parameters: IMAPParameters, *, timeout_seconds: int | None = None):
    self.parameters = parameters
    self.binding = access_binding(parameters)
    self._client: IMAPClient | None = None
    self._qresync_enabled = False
    self._lock = asyncio.Lock()
    self._socket_timeout = SocketTimeout(
      connect=timeout_seconds or 15, read=timeout_seconds or 30
    )

  async def __aenter__(self) -> "IMAPAdapter":
    try:
      await self._connect()
    except BaseException:
      await self._disconnect()
      raise
    return self

  async def __aexit__(self, exc_type, exc, traceback) -> None:
    del exc_type, exc, traceback
    await self._disconnect()

  @_serialized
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

  @_serialized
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

  @_serialized
  def discover_mailboxes(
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

  @_serialized
  def read_ordinary_changes(
    self,
    mailbox: MailboxFact,
    checkpoint: IMAPCheckpoint | None,
    first_horizon: datetime.datetime,
  ) -> MailboxChanges:
    client = self._connected()
    if checkpoint and checkpoint.uid_validity != mailbox.uid_validity:
      checkpoint = None
    selected, removed_uids = self._select(mailbox, checkpoint=checkpoint)
    highest_modseq = _highest_modseq(selected)
    if checkpoint is None:
      # A new UID namespace starts at the selected frontier, even for an empty search.
      frontier = max(0, _number(selected.get(b"UIDNEXT", 1)) - 1)
      new_uids = client.search(["SINCE", first_horizon.date()])
    else:
      frontier = checkpoint.last_uid
      new_uids = [
        uid for uid in client.search(["UID", f"{frontier + 1}:*"]) if uid > frontier
      ]

    uid_validity = mailbox.uid_validity
    messages = self._fetch_messages(
      uid_validity, new_uids, since=first_horizon if checkpoint is None else None
    )
    flag_changes: list[FlagChangeFact] = []
    if checkpoint and checkpoint.highest_modseq is not None and highest_modseq is not None:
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
        flags, modseq = _message_flags(response)
        flag_changes.append(
          FlagChangeFact(
            uid=int(uid), uid_validity=uid_validity, flags=flags, modseq=modseq
          )
        )
    return MailboxChanges(
      messages=messages,
      flag_changes=tuple(flag_changes),
      removed_uids=removed_uids,
      next_checkpoint=IMAPCheckpoint(
        uid_validity=uid_validity,
        last_uid=max(frontier, max(new_uids, default=0)),
        highest_modseq=highest_modseq,
      ),
    )

  def _select(
    self,
    mailbox: MailboxFact,
    *,
    checkpoint: IMAPCheckpoint | None = None,
    readonly: bool = False,
  ) -> tuple[dict[bytes, typing.Any], tuple[int, ...]]:
    name = mailbox.mailbox.name
    if self._qresync_enabled and checkpoint and checkpoint.highest_modseq is not None:
      selected, vanished = self._select_qresync(name, checkpoint)
    else:
      selected = self._connected().select_folder(name, readonly=readonly)
      vanished = ()
    if _number(selected[b"UIDVALIDITY"]) != mailbox.uid_validity:
      raise MailAdapterError("Mailbox UIDVALIDITY changed. Collect the mailbox again.")
    return selected, vanished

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

  @_serialized
  def read_backfill(
    self,
    mailbox: MailboxFact,
    interval: MailBackfillConfig,
  ) -> tuple[MessageFact, ...]:
    self._select(mailbox)
    criteria: list[typing.Any] = ["SINCE", interval.since]
    if interval.before is not None:
      criteria.extend(["BEFORE", interval.before])
    return self._fetch_messages(
      mailbox.uid_validity,
      self._connected().search(criteria),
      since=interval.since,
      before=interval.before,
    )

  def _fetch_messages(
    self,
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
    for page in batched(_message_headers(client, uids, start, end), 32):
      parts = {
        uid: tuple(_walk_body_structure(row.get(b"BODYSTRUCTURE"))) for uid, row, _ in page
      }
      bodies = _fetch_bodies(client, parts)
      for uid, fetched, internal_date in page:
        header = _response_value(fetched, b"BODY[HEADER]") or b""
        message = email.message_from_bytes(header, policy=email.policy.default)
        date = message.get("Date")
        flags, modseq = _message_flags(fetched)
        message_ids = _message_ids(str(message.get("Message-ID") or ""))
        result.append(
          MessageFact(
            uid=uid,
            uid_validity=uid_validity,
            internal_date=internal_date,
            root=CanonicalEmail(
              message_id=message_ids[0] if message_ids else None,
              email_id=_normalized_token(fetched.get(b"EMAILID")),
              subject=_decode_header(str(message.get("Subject") or "")),
              authored_at=date.datetime if isinstance(date, DateHeader) else None,
            ),
            participants=tuple(_participants(message)),
            mailing_list=_mailing_list(message),
            bodies=tuple(
              body for p in parts[uid] if (body := bodies.get((uid, p.part_id))) is not None
            ),
            mime_parts=tuple(p for p in parts[uid] if isinstance(p, MimePartFact)),
            in_reply_to=_message_ids(str(message.get("In-Reply-To") or "")),
            references=_message_ids(str(message.get("References") or "")),
            flags=flags,
            modseq=modseq,
          )
        )
    return tuple(result)

  @_serialized
  def mark_seen(self, mailbox: MailboxFact, uid: int) -> None:
    self._select(mailbox)
    self._connected().add_flags([uid], [b"\\Seen"], silent=True)

  @_serialized
  def fetch_part(self, mailbox: MailboxFact, uid: int, part_id: str) -> bytes:
    self._select(mailbox, readonly=True)
    response = self._connected().fetch([uid], [f"BODY.PEEK[{part_id}]"]).get(uid, {})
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
