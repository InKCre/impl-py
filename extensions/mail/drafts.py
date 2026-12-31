"""Explicit composition and IMAP draft save; no graph mutation or mail submission."""

from __future__ import annotations

import datetime
from email.errors import HeaderParseError, MessageError
from email.headerregistry import Address, AddressHeader, BaseHeader
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.policy import SMTP, default
from email.utils import format_datetime
from hashlib import sha256
import re
from typing import Annotated, cast
from uuid import uuid4

import fastapi
import pydantic

from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.source import SourceModel

from .adapter import (
  IMAPAdapter,
  MailAdapterError,
  MailDraftTargetError,
  create_mail_adapter,
)
from .reconcile import EMAIL_RESOLVER, MAILBOX_RESOLVER, _membership
from .schema import (
  CanonicalEmail,
  CanonicalMailbox,
  MailboxFact,
  ContainsRelation,
  MailSourceConfig,
  MailSourceState,
)
from .source import Source


class DraftError(ValueError):
  """Safe reason why a draft could not be prepared or saved."""


def _address(value: str) -> str:
  # Accept an addr-spec, never a display name, address list, or header field.
  if not value.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in value):
    raise ValueError("Expected an ASCII email address")
  try:
    address = Address(addr_spec=value)
  except (ValueError, HeaderParseError, IndexError):
    raise ValueError("Expected one email addr-spec") from None
  if not address.username or not address.domain or address.addr_spec != value:
    raise ValueError("Expected one email addr-spec")
  return value


MailAddress = Annotated[
  str, pydantic.StringConstraints(max_length=254), pydantic.AfterValidator(_address)
]
HeaderText = Annotated[
  str, pydantic.StringConstraints(max_length=998, pattern=r"^[^\x00-\x1f\x7f]*$")
]
MessageID = Annotated[
  str,
  pydantic.StringConstraints(max_length=512, pattern=r"^<[!#-;=?-~]+>$"),
]
Digest = Annotated[str, pydantic.StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class DraftFields(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  sender: MailAddress
  to: list[MailAddress] = pydantic.Field(default_factory=list, max_length=100)
  cc: list[MailAddress] = pydantic.Field(default_factory=list, max_length=100)
  bcc: list[MailAddress] = pydantic.Field(default_factory=list, max_length=100)
  subject: HeaderText = ""
  body: str = pydantic.Field(default="", max_length=1_000_000)


class PrepareDraft(DraftFields):
  source: int = pydantic.Field(gt=0)
  reply_to: int | None = pydantic.Field(
    default=None, gt=0, description="Existing Email Block ID"
  )

  @pydantic.model_validator(mode="after")
  def validate_reply(self) -> PrepareDraft:
    if self.reply_to is not None and (self.to or self.cc or self.bcc or self.subject):
      raise ValueError("Reply recipients and subject are derived from the original header")
    return self


class Draft(DraftFields):
  source: int = pydantic.Field(gt=0)
  binding_sha256: Digest
  message_id: str = pydantic.Field(pattern=r"^<[0-9a-f]{32}@inkcre\.invalid>$")
  date: pydantic.AwareDatetime
  in_reply_to: MessageID | None = None
  references: list[MessageID] = pydantic.Field(default_factory=list, max_length=100)

  def render(self) -> bytes:
    message = EmailMessage(policy=SMTP)
    message["From"] = Address(addr_spec=self.sender)
    for name, recipients in (("To", self.to), ("Cc", self.cc), ("Bcc", self.bcc)):
      if recipients:
        message[name] = tuple(Address(addr_spec=recipient) for recipient in recipients)
    message["Subject"] = self.subject
    message["Message-ID"] = self.message_id
    message["Date"] = format_datetime(self.date)
    if self.in_reply_to is not None:
      message["In-Reply-To"] = self.in_reply_to
    if self.references:
      message["References"] = " ".join(self.references)
    message.set_content(self.body, charset="utf-8", cte="quoted-printable")
    return message.as_bytes()


class DraftPreview(pydantic.BaseModel):
  draft: Draft
  message: str
  sha256: Digest


class SaveDraft(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  draft: Draft
  sha256: Digest
  mailbox: HeaderText | None = None


class SavedDraft(pydantic.BaseModel):
  source: int
  mailbox: str
  message_id: str
  already_present: bool


class ReplyOccurrence(pydantic.BaseModel):
  mailbox: MailboxFact
  uid: int
  message_id: str | None


async def _source_and_occurrence(
  source_id: int, email_id: int | None
) -> tuple[SourceModel, ReplyOccurrence | None]:
  """Resolve the selected Email only through mailboxes managed by this Source."""
  async with source_uow() as uow:
    source = await uow.sources.get(source_id)
    if source is None or source.type != f"{Source.__module__}.{Source.__qualname__}":
      raise DraftError("Expected an existing Mail Source")
    if email_id is None:
      return source, None
    email = await uow.graph.blocks.get(email_id)
    if email is None or email.resolver != EMAIL_RESOLVER or source.block is None:
      raise DraftError("Email is not available from this Mail Source")
    root = CanonicalEmail.model_validate_json(email.content)
    managed = await uow.graph.relations.get(
      source.block, include_in=False, content="manages"
    )
    mailbox_ids = {relation.to_block_id for relation in managed}
    occurrences = await uow.graph.relations.get(email_id, include_out=False)
    for relation in sorted(occurrences, key=lambda item: item.from_block_id):
      value = _membership(relation)
      if (
        relation.from_block_id not in mailbox_ids
        or not value
        or "uid_validity" not in value
      ):
        continue
      mailbox = await uow.graph.blocks.get(relation.from_block_id)
      if mailbox is None or mailbox.resolver != MAILBOX_RESOLVER:
        continue
      locator = ContainsRelation.model_validate(value)
      return source, ReplyOccurrence(
        mailbox=MailboxFact(
          mailbox=CanonicalMailbox.model_validate_json(mailbox.content),
          uid_validity=locator.uid_validity,
        ),
        uid=locator.uid,
        message_id=root.message_id,
      )
  raise DraftError("Email is not available from this Mail Source")


def _adapter(source: SourceModel, *, require_collected: bool = False) -> IMAPAdapter:
  try:
    setup = MailSourceConfig.model_validate(source.config)
    state = MailSourceState.model_validate(source.state or {})
  except pydantic.ValidationError:
    raise DraftError("Mail Source configuration is invalid") from None
  adapter = create_mail_adapter(setup.protocol, setup.parameters)
  if (state.binding is None and require_collected) or (
    state.binding is not None and state.binding != adapter.binding
  ):
    raise DraftError("Mail Source access binding is unavailable or has changed")
  return adapter


def _binding(adapter: IMAPAdapter) -> str:
  return sha256(adapter.binding.model_dump_json().encode()).hexdigest()


def _reply_fields(headers: bytes, occurrence: ReplyOccurrence) -> dict:
  parent = BytesHeaderParser(policy=default).parsebytes(headers)
  if parent.defects:
    raise DraftError("Original email has malformed headers")
  recipient_header = "Reply-To" if "Reply-To" in parent else "From"
  recipients = parent.get_all(recipient_header, [])
  if len(recipients) != 1 or not isinstance(recipients[0], AddressHeader):
    raise DraftError("Original email does not have an unambiguous reply address")
  recipient = recipients[0]
  if cast(BaseHeader, recipient).defects or len(recipient.addresses) != 1:
    raise DraftError("Original email does not have an unambiguous reply address")
  address = _address(recipient.addresses[0].addr_spec)
  subjects = parent.get_all("Subject", [])
  if len(subjects) > 1 or any(header.defects for header in subjects):
    raise DraftError("Original email does not have an unambiguous subject")
  subject = str(subjects[0]) if subjects else ""
  if not re.match(r"^re\s*:", subject, re.IGNORECASE):
    subject = "Re: " + subject
  identities = parent.get_all("Message-ID", [])
  if len(identities) > 1 or any(header.defects for header in identities):
    raise DraftError("Original email does not have an unambiguous Message-ID")
  identity = str(identities[0]).strip() if identities else None
  if occurrence.message_id is not None and identity != f"<{occurrence.message_id}>":
    raise DraftError("Original email no longer matches the collected Message-ID")
  if identity is None:
    return {"to": [address], "subject": subject}
  # Preserve only complete message-id tokens. Never copy untrusted header strings.
  ancestors = parent.get_all("References", []) or parent.get_all("In-Reply-To", [])
  references = list(dict.fromkeys(re.findall(r"<[^<>\s]+>", " ".join(map(str, ancestors)))))
  references = [item for item in references if item != identity][-99:]
  return {
    "to": [address],
    "subject": subject,
    "in_reply_to": identity,
    "references": [*references, identity],
  }


async def prepare_draft(parameters: PrepareDraft) -> DraftPreview:
  source, occurrence = await _source_and_occurrence(parameters.source, parameters.reply_to)
  adapter = _adapter(source, require_collected=occurrence is not None)
  fields = parameters.model_dump(exclude={"reply_to"})
  if occurrence is not None:
    async with adapter:
      headers = await adapter.fetch_part(occurrence.mailbox, occurrence.uid, "HEADER")
    try:
      fields.update(_reply_fields(headers, occurrence))
    except DraftError:
      raise
    except (ValueError, MessageError):
      raise DraftError(
        "Original email has unsupported or ambiguous reply headers"
      ) from None
  try:
    draft = Draft(
      **fields,
      binding_sha256=_binding(adapter),
      message_id=f"<{uuid4().hex}@inkcre.invalid>",
      date=datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0),
    )
    message = draft.render()
    text = message.decode("ascii")
  except (ValueError, MessageError):
    raise DraftError("Draft content is invalid") from None
  return DraftPreview(draft=draft, message=text, sha256=sha256(message).hexdigest())


async def save_draft(parameters: SaveDraft) -> SavedDraft:
  draft = parameters.draft
  try:
    message = draft.render()
  except (ValueError, MessageError):
    raise DraftError("Draft content is invalid") from None
  if sha256(message).hexdigest() != parameters.sha256:
    raise DraftError("Draft differs from the reviewed preview")
  source, _ = await _source_and_occurrence(draft.source, None)
  adapter = _adapter(source)
  if _binding(adapter) != draft.binding_sha256:
    raise DraftError("Mail Source access binding changed since composition")
  async with adapter:
    mailbox, existing = await adapter.append_draft(
      parameters.mailbox, draft.message_id, message
    )
  return SavedDraft(
    source=draft.source,
    mailbox=mailbox,
    message_id=draft.message_id,
    already_present=existing,
  )


def register_draft_apis(router: fastapi.APIRouter) -> None:
  @router.post("/drafts/prepare")
  async def prepare(body: PrepareDraft, response: fastapi.Response) -> DraftPreview:
    response.headers["Cache-Control"] = "no-store"
    try:
      return await prepare_draft(body)
    except DraftError as error:
      raise fastapi.HTTPException(422, str(error)) from None
    except pydantic.ValidationError:
      raise fastapi.HTTPException(422, "Mail provenance is invalid") from None
    except MailAdapterError:
      raise fastapi.HTTPException(502, "Unable to read original email from IMAP") from None

  @router.post("/drafts/save")
  async def save(body: SaveDraft, response: fastapi.Response) -> SavedDraft:
    response.headers["Cache-Control"] = "no-store"
    try:
      return await save_draft(body)
    except DraftError as error:
      raise fastapi.HTTPException(422, str(error)) from None
    except pydantic.ValidationError:
      raise fastapi.HTTPException(422, "Mail provenance is invalid") from None
    except MailDraftTargetError as error:
      raise fastapi.HTTPException(422, str(error)) from None
    except MailAdapterError:
      raise fastapi.HTTPException(
        502, "Unable to confirm draft save. Check the mailbox before retrying."
      ) from None
