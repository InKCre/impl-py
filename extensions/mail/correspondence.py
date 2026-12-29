"""Read correspondence evidence from Mail's existing participant graph."""

from datetime import date, datetime, UTC
from typing import Annotated

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  StringConstraints,
  TypeAdapter,
  ValidationError,
)
from pydantic import field_validator, model_validator

from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  ProgramContext,
)
from inkcre_core.schemas.info_base.block import BlockModel

from .adapter import _canonical_address
from .reconcile import EMAIL_ADDRESS_RESOLVER, EMAIL_RESOLVER
from .schema import (
  CanonicalEmail,
  CanonicalEmailAddress,
  ParticipantRelation,
  ParticipantRole,
)


ID = Annotated[int, Field(gt=0, strict=True)]
Address = Annotated[
  str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)
]
DEFAULT_ROLES: tuple[ParticipantRole, ...] = ("from", "to", "cc")


class AddressesInput(BaseModel):
  model_config = ConfigDict(extra="forbid")

  blocks: list[ID] = Field(min_length=1, max_length=100)


class AddressRecord(BaseModel):
  block: int
  address: str


class AddressesResult(BaseModel):
  addresses: list[AddressRecord]
  missing: list[int]


class CorrespondenceInput(BaseModel):
  model_config = ConfigDict(extra="forbid")

  addresses: list[Address] = Field(min_length=1, max_length=100)
  roles: list[ParticipantRole] = Field(
    default_factory=lambda: list(DEFAULT_ROLES), min_length=1, max_length=6
  )
  since: date | None = None
  before: date | None = None
  limit: int = Field(default=25, ge=1, le=100, strict=True)
  cursor: ID | None = None

  @field_validator("addresses")
  @classmethod
  def normalize_addresses(cls, values: list[str]) -> list[str]:
    return list(dict.fromkeys(_normalize_address(value) for value in values))

  @model_validator(mode="after")
  def validate_window(self) -> "CorrespondenceInput":
    if self.since is not None and self.before is not None and self.since >= self.before:
      raise ValueError("since must be earlier than before")
    return self


class ParticipantEvidence(ParticipantRelation):
  relation: int
  address_block: int
  address: str


class CorrespondenceRecord(BaseModel):
  block: int
  message_id: str | None
  subject: str | None
  authored_at: datetime | None
  participants: list[ParticipantEvidence]


class CorrespondencePage(BaseModel):
  emails: list[CorrespondenceRecord]
  next_cursor: int | None


def _normalize_address(address: str) -> str:
  if any(ord(character) < 32 or ord(character) == 127 for character in address):
    raise ValueError("Expected a mailbox address without control characters")
  if "<" in address or ">" in address:
    raise ValueError("Expected an addr-spec without a display name")
  return _canonical_address(address)


def _address_value(block: BlockModel) -> str | None:
  if block.resolver != EMAIL_ADDRESS_RESOLVER or block.storage is not None:
    return None
  try:
    address = CanonicalEmailAddress.model_validate_json(block.content, strict=True).address
    if _normalize_address(address) == address:
      return address
  except ValueError:
    pass
  return None


def _within_window(email: CanonicalEmail, query: CorrespondenceInput) -> bool:
  if query.since is None and query.before is None:
    return True
  if email.authored_at is None:
    return False
  authored_at = email.authored_at
  if authored_at.tzinfo is None:
    authored_at = authored_at.replace(tzinfo=UTC)
  try:
    day = authored_at.astimezone(UTC).date()
  except OverflowError:
    return False
  return (query.since is None or day >= query.since) and (
    query.before is None or day < query.before
  )


async def mail_addresses(context: ProgramContext, query: AddressesInput) -> AddressesResult:
  addresses = {
    block.id: address
    for block in await context.graph.blocks.get_many(query.blocks)
    if block.id is not None and (address := _address_value(block)) is not None
  }
  requested = tuple(dict.fromkeys(query.blocks))
  return AddressesResult(
    addresses=[
      AddressRecord(block=block, address=addresses[block])
      for block in requested
      if block in addresses
    ],
    missing=[block for block in requested if block not in addresses],
  )


async def mail_correspondence(
  context: ProgramContext, query: CorrespondenceInput
) -> CorrespondencePage:
  graph = context.graph
  addresses = {
    block.id: address
    for block in await graph.blocks.find_json_field_many(
      (EMAIL_ADDRESS_RESOLVER,), "address", query.addresses
    )
    if block.id is not None
    and (address := _address_value(block)) is not None
    and address in query.addresses
  }
  candidates = await graph.blocks.get_incoming_block_page(
    addresses.keys(),
    resolvers=(EMAIL_RESOLVER,),
    limit=query.limit + 1,
    before=query.cursor,
  )
  selected = candidates[: query.limit]
  emails: dict[int, CorrespondenceRecord] = {}
  for block in selected:
    if block.id is None or block.storage is not None:
      continue
    try:
      email = CanonicalEmail.model_validate_json(block.content, strict=True)
    except ValidationError:
      continue
    if _within_window(email, query):
      emails[block.id] = CorrespondenceRecord(
        block=block.id,
        message_id=email.message_id,
        subject=email.subject,
        authored_at=email.authored_at,
        participants=[],
      )

  relations = await graph.relations.get_outgoing_many(
    emails.keys(), to_ids=addresses.keys()
  )
  for relation in sorted(relations, key=lambda value: value.id or 0):
    if relation.id is None:
      continue
    try:
      participant = ParticipantRelation.model_validate_json(relation.content, strict=True)
    except ValidationError:
      continue
    if participant.role in query.roles:
      emails[relation.from_block_id].participants.append(
        ParticipantEvidence(
          role=participant.role,
          order=participant.order,
          display_name=participant.display_name,
          relation=relation.id,
          address_block=relation.to_block_id,
          address=addresses[relation.to_block_id],
        )
      )
  return CorrespondencePage(
    emails=[email for email in emails.values() if email.participants],
    next_cursor=selected[-1].id if len(candidates) > query.limit else None,
  )


CORRESPONDENCE_GUIDE = """
使用 mail_addresses 从已确认的 EmailAddress Block ID 取得归档地址。
使用 mail_correspondence 按地址查询已收录的邮件和参与者证据。
地址匹配保留本地部分大小写，并规范化域名。默认角色为 from、to、cc。
日期按邮件的 Date 转为 UTC，缺时区时按 UTC 解释。since 含当日，before 不含当日。
有日期边界时排除缺日期邮件。
每封邮件按块 ID 倒序仅返回一次，保留匹配的参与关系和地址块 ID。
分页保持地址、角色、日期一致，使用 next_cursor 继续，直至 null。
过滤可能产生短页或空页，请继续使用非空 next_cursor。
以上查询只读取归档，保留远端邮箱状态。
""".strip()

CORRESPONDENCE_FUNCTIONS = (
  Function(
    "addresses",
    "Read Mail address Blocks by exact IDs.",
    AddressesInput,
    TypeAdapter(AddressesResult),
    mail_addresses,
  ),
  Function(
    "correspondence",
    "Read Mail correspondence and matching participant evidence.",
    CorrespondenceInput,
    TypeAdapter(CorrespondencePage),
    mail_correspondence,
  ),
)

PROGRAM = ExtensionProgram(
  description="Read archived Mail correspondence.",
  guide=CORRESPONDENCE_GUIDE,
  functions=CORRESPONDENCE_FUNCTIONS,
)
