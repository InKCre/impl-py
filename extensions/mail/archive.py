"""Read local message files and project their RFC822/MIME content."""

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import email.message
import email.policy
import mailbox
import os
import re
import stat
import typing

from .adapter import parse_message_headers
from .schema import ArchiveMessageFact, BodyFact, CanonicalMimePart, MimePartFact


ArchiveFormat = typing.Literal["auto", "eml", "maildir", "mbox"]

_MAILDIR_FLAGS = {
  "D": "\\Draft",
  "F": "\\Flagged",
  "R": "\\Answered",
  "S": "\\Seen",
  "T": "\\Deleted",
}
_MBOX_FLAGS = {
  "R": "\\Seen",
  "A": "\\Answered",
  "F": "\\Flagged",
  "D": "\\Deleted",
  "T": "\\Draft",
}


class ArchiveReadError(ValueError):
  """Controlled diagnostic about an unavailable local archive input."""


class ArchiveParseError(ValueError):
  """Controlled diagnostic about a malformed message, without message content."""


@dataclass(frozen=True)
class ArchiveInput:
  location: str
  raw: bytes | None = None
  flags: tuple[str, ...] = ()
  mbox: bool = False
  error: str | None = None


@dataclass(frozen=True)
class ParsedArchiveMessage:
  fact: ArchiveMessageFact
  raw: bytes
  attachments: dict[str, bytes]
  warnings: tuple[str, ...]


def _file_message(path: Path, location: str, flags: tuple[str, ...] = ()) -> ArchiveInput:
  try:
    return ArchiveInput(location, path.read_bytes(), flags)
  except OSError:
    return ArchiveInput(location, error="Cannot read message file")


def _maildir_message(directory: int, folder: str, name: str) -> ArchiveInput | None:
  location = f"{folder}/{name}"
  try:
    mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
    if stat.S_ISLNK(mode):
      return ArchiveInput(location, error="Symbolic links are not allowed in a Maildir")
    if name.startswith("."):
      return None
    if not stat.S_ISREG(mode):
      return ArchiveInput(location, error="Maildir entry is not a regular file")
    # Use a directory-relative, no-follow open so a replacement between
    # inspection and opening cannot turn a mail file into an external link.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
      if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return ArchiveInput(location, error="Maildir entry is not a regular file")
      raw = stream.read()
  except OSError:
    return ArchiveInput(location, error="Cannot read Maildir message file")
  _, _, suffix = name.rpartition(":2,")
  flags = tuple(flag for code, flag in _MAILDIR_FLAGS.items() if code in suffix)
  return ArchiveInput(location, raw, flags)


def _read_maildir(path: Path) -> Iterator[ArchiveInput]:
  directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  try:
    root = os.open(path, directories)
  except OSError:
    raise ArchiveReadError(
      "Maildir must be a readable, non-symbolic-link directory"
    ) from None
  try:
    for name in ("new", "cur"):
      try:
        folder = os.open(name, directories, dir_fd=root)
      except OSError:
        yield ArchiveInput(
          name, error="Maildir folder must be a readable, non-symbolic-link directory"
        )
        continue
      try:
        for item in sorted(os.listdir(folder)):
          message = _maildir_message(folder, name, item)
          if message is not None:
            yield message
      except OSError:
        yield ArchiveInput(name, error="Cannot list Maildir folder")
      finally:
        os.close(folder)
  finally:
    os.close(root)


def read_archive(path: Path, format_: ArchiveFormat) -> Iterator[ArchiveInput]:
  """Yield messages without creating or moving any files in the archive."""
  if format_ == "auto":
    if path.is_dir():
      format_ = "maildir"
    elif path.suffix.lower() == ".mbox":
      format_ = "mbox"
    else:
      with path.open("rb") as stream:
        format_ = "mbox" if stream.read(5) == b"From " else "eml"

  if format_ == "eml":
    yield _file_message(path, path.name)
    return

  if format_ == "maildir":
    yield from _read_maildir(path)
    return

  with path.open("rb") as stream:
    first = stream.readline()
    if first and not first.startswith(b"From "):
      raise ArchiveReadError("mbox must start with a From envelope line")
  box = mailbox.mbox(path, create=False)
  try:
    for index, key in enumerate(box.iterkeys(), start=1):
      location = f"{path.name}#{index}"
      try:
        raw = box.get_bytes(key)
        # mboxrd quotes body lines beginning with zero or more ">" and "From ".
        raw = re.sub(rb"(?m)^>(?=>*From )", b"", raw)
      except (OSError, KeyError):
        yield ArchiveInput(location, error="Cannot read mbox message")
      else:
        yield ArchiveInput(location, raw, mbox=True)
  finally:
    box.close()


def _header(part: email.message.Message, name: str) -> str | None:
  value = part.get(name)
  return value.strip() or None if value is not None else None


def _decoded_bytes(part: email.message.Message) -> bytes:
  payload = part.get_payload(decode=True)
  if isinstance(payload, bytes):
    return payload
  # The email parser represents encapsulated RFC822 messages as Message objects.
  children = part.get_payload()
  if part.get_content_type() == "message/rfc822" and isinstance(children, list):
    if len(children) == 1 and isinstance(children[0], email.message.Message):
      return children[0].as_bytes(policy=email.policy.SMTP)
  raise ArchiveParseError("Cannot decode MIME part")


def parse_archive_message(item: ArchiveInput) -> ParsedArchiveMessage:
  if item.raw is None:
    raise ArchiveReadError(item.error or "Message bytes are unavailable")
  message = email.message_from_bytes(item.raw, policy=email.policy.default)
  if not message.keys():
    raise ArchiveParseError("Message contains no RFC822 headers")
  headers = parse_message_headers(message)
  warnings: list[str] = []
  if _header(message, "Date") and headers.root.authored_at is None:
    warnings.append("Invalid Date header")

  bodies: list[BodyFact] = []
  mime_parts: list[MimePartFact] = []
  attachments: dict[str, bytes] = {}

  def walk(
    part: email.message.Message, prefix: str = "", groups: tuple[str, ...] = ()
  ) -> None:
    media_type = part.get_content_type()
    disposition = part.get_content_disposition()
    filename = part.get_filename()
    if part.is_multipart() and media_type.startswith("multipart/"):
      if media_type == "multipart/alternative":
        groups = (*groups, prefix or "root")
      children = part.get_payload()
      if not isinstance(children, list):
        raise ArchiveParseError("Malformed multipart payload")
      for index, child in enumerate(children, start=1):
        if not isinstance(child, email.message.Message):
          raise ArchiveParseError("Malformed multipart component")
        child_prefix = f"{prefix}.{index}" if prefix else str(index)
        walk(child, child_prefix, groups)
      return

    part_id = prefix or "1"
    data = _decoded_bytes(part)
    charset = part.get_content_charset()
    if (
      media_type in ("text/plain", "text/html")
      and disposition != "attachment"
      and filename is None
    ):
      try:
        content = data.decode(charset or "utf-8")
      except (LookupError, UnicodeDecodeError):
        warnings.append(f"MIME part {part_id}: undecodable text charset")
        try:
          content = data.decode(charset or "utf-8", errors="replace")
        except LookupError:
          content = data.decode("utf-8", errors="replace")
      bodies.append(
        BodyFact(
          part_id=part_id,
          media_type=typing.cast(typing.Literal["text/plain", "text/html"], media_type),
          content=content,
          alternative_groups=groups,
        )
      )
      return

    content_id = _header(part, "Content-ID")
    if content_id and content_id.startswith("<") and content_id.endswith(">"):
      content_id = content_id[1:-1].strip()
    mime_parts.append(
      MimePartFact(
        part_id=part_id,
        role="attachment"
        if disposition == "attachment" or filename is not None
        else "inline",
        metadata=CanonicalMimePart(
          media_type=media_type,
          charset=charset,
          filename=filename,
          content_id=content_id,
          description=_header(part, "Content-Description"),
          transfer_encoding=_header(part, "Content-Transfer-Encoding"),
          content_location=_header(part, "Content-Location"),
        ),
      )
    )
    attachments[part_id] = data

  walk(message)
  for part in message.walk():
    # Inspect after decoding, since the parser discovers transfer encoding defects lazily.
    defects = [type(defect).__name__ for defect in part.defects]
    if defects:
      raise ArchiveParseError("Malformed MIME: " + ", ".join(defects))
    for _, value in part.items():
      for defect in getattr(value, "defects", ()):
        warnings.append(f"Header defect: {type(defect).__name__}")

  flags = item.flags
  if item.mbox:
    observed = (_header(message, "Status") or "") + (_header(message, "X-Status") or "")
    # In an mbox, R (read) is in Status and A (answered) is in X-Status.
    flags = tuple(flag for code, flag in _MBOX_FLAGS.items() if code in observed)

  fact = ArchiveMessageFact(
    archive_sha256=sha256(item.raw).hexdigest(),
    root=headers.root,
    mailing_list=headers.mailing_list,
    participants=headers.participants,
    in_reply_to=headers.in_reply_to,
    references=headers.references,
    flags=flags,
    bodies=tuple(bodies),
    mime_parts=tuple(mime_parts),
  )
  return ParsedArchiveMessage(fact, item.raw, attachments, tuple(dict.fromkeys(warnings)))
