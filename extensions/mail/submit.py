"""Local, interactive SMTP submission of a previously reviewed single .eml file.

Run this file directly with Python. It deliberately has no Core or Mail Source imports.
"""

from argparse import ArgumentParser
from contextlib import suppress
from dataclasses import dataclass
from email.errors import MessageError
from email.headerregistry import AddressHeader, BaseHeader
from email.parser import BytesParser
from email.policy import SMTP
from getpass import GetPassWarning, getpass
from hashlib import sha256
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import warnings
from typing import cast


class SubmissionError(ValueError):
  pass


@dataclass(frozen=True)
class ReviewedMessage:
  sender: str
  to: tuple[str, ...]
  cc: tuple[str, ...]
  bcc: tuple[str, ...]
  subject: str
  message_id: str
  wire: bytes

  @property
  def recipients(self) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*self.to, *self.cc, *self.bcc)))


def _addresses(message, header: str) -> tuple[str, ...]:
  fields = message.get_all(header, [])
  if not fields:
    return ()
  if len(fields) != 1 or not isinstance(fields[0], AddressHeader):
    raise SubmissionError(f"Invalid or repeated {header} header")
  field = fields[0]
  if cast(BaseHeader, field).defects:
    raise SubmissionError(f"Malformed {header} header")
  addresses = []
  for address in field.addresses:
    spec = address.addr_spec
    if (
      not address.domain
      or not address.username
      or not spec.isascii()
      or any(ord(character) < 32 or ord(character) == 127 for character in spec)
    ):
      raise SubmissionError(f"Unsupported {header} address")
    addresses.append(spec)
  return tuple(addresses)


def read_message(raw: bytes) -> ReviewedMessage:
  message = BytesParser(policy=SMTP.clone(cte_type="7bit")).parsebytes(raw)
  if any(part.defects for part in message.walk()):
    raise SubmissionError("Malformed MIME message")
  if any(name.lower().startswith("resent-") for name in message.keys()):
    raise SubmissionError("Resent-* headers are unsupported")
  sender = _addresses(message, "From")
  if len(sender) != 1 or "Sender" in message:
    raise SubmissionError("Expected exactly one From address and no Sender header")
  to, cc, bcc = (_addresses(message, header) for header in ("To", "Cc", "Bcc"))
  if not (to or cc or bcc):
    raise SubmissionError("Expected at least one To, Cc or Bcc recipient")
  identities = message.get_all("Message-ID", [])
  if len(identities) != 1 or identities[0].defects:
    raise SubmissionError("Expected a unique, valid Message-ID")
  identity = str(identities[0]).strip()
  if not re.fullmatch(r"<[!#-;=?-~]+>", identity):
    raise SubmissionError("Unsupported Message-ID")
  subjects = message.get_all("Subject", [])
  if len(subjects) > 1 or any(header.defects for header in subjects):
    raise SubmissionError("Invalid or repeated Subject header")
  # Bcc recipients are part of the reviewed envelope only.
  del message["Bcc"]
  wire = message.as_bytes()
  if not wire.isascii():
    raise SubmissionError("Message requires unsupported SMTPUTF8 or binary transfer")
  return ReviewedMessage(
    sender[0], to, cc, bcc, str(message.get("Subject", "")), identity, wire
  )


def _submission_marker(message_id: str) -> Path:
  directory = Path.home() / ".local" / "state" / "inkcre" / "mail-submissions"
  return directory / sha256(message_id.encode("ascii")).hexdigest()


def _claim_submission(marker: Path) -> None:
  marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  # Claim the Message-ID before DATA, including across local processes.
  fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
  try:
    os.fsync(fd)
  finally:
    os.close(fd)
  directory = os.open(marker.parent, os.O_RDONLY)
  try:
    os.fsync(directory)
  finally:
    os.close(directory)


def _connect(host: str, port: int, starttls: bool) -> smtplib.SMTP:
  context = ssl.create_default_context()
  if not starttls:
    return smtplib.SMTP_SSL(host, port, timeout=30, context=context)
  client = smtplib.SMTP(host, port, timeout=30)
  try:
    client.ehlo()
    client.starttls(context=context)
    client.ehlo()
    return client
  except BaseException:
    client.close()
    raise


def submit(  # noqa: PLR0913 - one explicit SMTP connection and message
  message: ReviewedMessage,
  host: str,
  port: int,
  starttls: bool,
  username: str,
  password: str,
) -> None:
  marker = _submission_marker(message.message_id)
  if marker.exists():
    raise SubmissionError("This Message-ID already has a local submission record")
  client = _connect(host, port, starttls)
  try:
    client.login(username, password)
    if client.mail(message.sender)[0] != 250:
      raise SubmissionError("SMTP rejected the envelope sender; no message submitted")
    # Complete every RCPT before sending DATA. No partial-recipient submission.
    for recipient in message.recipients:
      if client.rcpt(recipient)[0] not in (250, 251, 252):
        raise SubmissionError("SMTP rejected a recipient; no message submitted")
    try:
      _claim_submission(marker)
    except FileExistsError:
      raise SubmissionError(
        "This Message-ID already has a local submission record"
      ) from None
    try:
      code, _ = client.data(message.wire)
      if code != 250:
        raise SubmissionError("SMTP did not confirm submission")
    except (OSError, smtplib.SMTPException, SubmissionError, KeyboardInterrupt):
      raise SubmissionError(
        "SMTP submission is unconfirmed; check with your mail provider "
        "before any new attempt. "
        "This Message-ID is blocked locally."
      ) from None
  finally:
    # Closing the socket must not convert a confirmed DATA into a retry opportunity.
    with suppress(OSError):
      client.close()


def main() -> int:
  parser = ArgumentParser(description=__doc__)
  parser.add_argument("file", type=Path, help="One reviewed RFC 5322 .eml file")
  parser.add_argument("--host", required=True)
  parser.add_argument("--port", type=int)
  parser.add_argument("--security", choices=("tls", "starttls"), default="tls")
  parser.add_argument("--username", required=True)
  args = parser.parse_args()
  port = (
    args.port if args.port is not None else (587 if args.security == "starttls" else 465)
  )
  if not 1 <= port <= 65535:
    parser.error("SMTP port must be between 1 and 65535")
  if not sys.stdin.isatty() or not sys.stdout.isatty():
    parser.error("Interactive terminal input and output are required")
  try:
    raw = args.file.read_bytes()
    message = read_message(raw)
    if _submission_marker(message.message_id).exists():
      raise SubmissionError("This Message-ID already has a local submission record")
    print(f"SMTP: {args.host!r}:{port} ({args.security}), username: {args.username!r}")
    print(
      f"From: {message.sender!r}\nTo: {message.to!r}\n"
      f"Cc: {message.cc!r}\nBcc: {message.bcc!r}"
    )
    print(f"Subject: {message.subject!r}\nMessage-ID: {message.message_id!r}")
    print(f"Reviewed file: {str(args.file)!r}\nSHA-256: {sha256(raw).hexdigest()}")
    if input("Type SEND to submit this exact message and recipients: ") != "SEND":
      print("Cancelled")
      return 1
    with warnings.catch_warnings():
      warnings.simplefilter("error", GetPassWarning)
      password = getpass("SMTP password: ")
    submit(message, args.host, port, args.security == "starttls", args.username, password)
  except SubmissionError as error:
    print(str(error), file=sys.stderr)
    return 1
  except (KeyboardInterrupt, EOFError):
    print("Cancelled", file=sys.stderr)
    return 1
  except (OSError, smtplib.SMTPException, ValueError, MessageError, GetPassWarning):
    print("Unable to read the message or establish SMTP submission", file=sys.stderr)
    return 1
  print("SMTP server accepted the message")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
