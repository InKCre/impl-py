"""Read contact identities and invitation facts from active DAV collections."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import batched, islice
from typing import Annotated, Any, Literal
import unicodedata
from urllib.parse import unquote

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  TypeAdapter,
  field_validator,
  model_validator,
)
import vobject  # pyrefly: ignore[untyped-import]

from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  ProgramContext,
)
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters, ResolverEquality

from .codec import CALENDAR_COMPONENTS
from .schema import (
  CALENDAR,
  COLLECTION,
  CONTACT,
  MEMBER,
  PROPERTY_PREFIX,
  CollectionContent,
  GraphContent,
  PropertyLink,
)

ID = Annotated[int, Field(strict=True, gt=0, lt=2**31)]
Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
SearchText = Annotated[str, Field(min_length=1, max_length=512)]
# Each call seeks through at most this many candidate calendar resources,
# even if its address filter finds no invitations.
INVITATION_SCAN_LIMIT = 50


class Input(BaseModel):
  model_config = ConfigDict(extra="forbid")


def normalized_name(value: str) -> str:
  return unicodedata.normalize("NFC", value.strip()).casefold()


def mailbox(value: str) -> str | None:
  value = value.strip()
  if value.lower().startswith("mailto:"):
    value = value[7:]
    if "?" in value or "#" in value:
      return None
    value = unquote(value)
  if (
    value.count("@") != 1
    or not all(value.split("@"))
    or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
  ):
    return None
  local, _, domain = value.partition("@")
  try:
    canonical_domain = (
      domain.lower()
      if domain.startswith("[") and domain.endswith("]")
      else domain.encode("idna").decode("ascii").lower()
    )
  except UnicodeError:
    return None
  return f"{local}@{canonical_domain}"


def validated_mailbox(value: str) -> str:
  result = mailbox(value)
  if result is None:
    raise ValueError("expected an email address or mailto URI")
  return result


class Contacts(Input):
  contact: ID | None = None
  collection: ID | None = None
  email: SearchText | None = None
  name: SearchText | None = None
  limit: Limit = 50
  after: ID | None = None

  @field_validator("email")
  @classmethod
  def email_address(cls, value: str | None) -> str | None:
    return validated_mailbox(value) if value is not None else None

  @field_validator("name")
  @classmethod
  def name_text(cls, value: str | None) -> str | None:
    if value is None:
      return None
    normalized = normalized_name(value)
    if not normalized:
      raise ValueError("name must be non-empty")
    return normalized

  @model_validator(mode="after")
  def direct_lookup(self):
    if self.contact is not None and self.after is not None:
      raise ValueError("contact cannot be combined with after")
    return self


class InvitationCursor(Input):
  block: ID
  # Zero means the block was fully scanned. A positive offset resumes at
  # that block after the specified number of matching facts.
  offset: Annotated[int, Field(strict=True, ge=0, le=1_000_000)] = 0


class Invitations(Input):
  addresses: Annotated[list[SearchText], Field(min_length=1, max_length=50)]
  collection: ID | None = None
  limit: Limit = 50
  after: InvitationCursor | None = None

  @field_validator("addresses")
  @classmethod
  def email_addresses(cls, values: list[str]) -> list[str]:
    return list(dict.fromkeys(validated_mailbox(value) for value in values))


class ContactRecord(BaseModel):
  block: int
  collection: int
  addressbook: str
  name: str
  emails: list[str]


class ContactPage(BaseModel):
  contacts: list[ContactRecord]
  next: int | None
  complete: bool
  scanned: int
  omitted: list[int]


class InvitationRecord(BaseModel):
  block: int
  collection: int
  calendar: str
  uid: str
  component: str
  role: Literal["organizer", "attendee"]
  address: str
  cal_address: str
  partstat: str | None
  recurrence_id: str | None
  recurrence_id_params: dict[str, list[str]]
  dtstart: str | None
  dtstart_params: dict[str, list[str]]
  summary: str | None


class InvitationPage(BaseModel):
  invitations: list[InvitationRecord]
  next: InvitationCursor | None
  complete: bool
  scanned: int
  omitted: list[int]


@dataclass
class Root:
  block: BlockModel
  collection: int
  path: str


@dataclass
class RootPage:
  ids: list[int]
  roots: dict[int, Root]
  more: bool
  omitted: list[int]


async def candidate_page(  # noqa: PLR0913
  graph: GraphUnitOfWork,
  resolver: str,
  *,
  after: int | None,
  limit: int,
  collection: int | None,
  direct: int | None = None,
) -> RootPage:
  direct_block = None
  if direct is not None:
    block = await graph.blocks.get(direct)
    if block is not None and block.resolver == resolver:
      direct_block = block
    ids = [direct] if direct_block is not None else []
    more = False
  else:
    rows = await graph.blocks.query_blocks(
      BlockQueryFilters(resolver=ResolverEquality(eq=resolver)), limit=limit, after=after
    )
    more = len(rows) > limit
    ids = [row["id"] for row in rows[:limit]]

  # Membership is the publication authority. Read collection Blocks for
  # candidate members, without loading all members of any collection.
  edges = await graph.relations.get_for_endpoints(ids, contents=(MEMBER,))
  owner_ids = {edge.from_ for edge in edges if edge.to_ in ids}
  owners: dict[int, CollectionContent] = {}
  invalid_owners: set[int] = set()
  owner_blocks = [
    owner
    for batch in batched(owner_ids, 1000)
    for owner in await graph.blocks.get_many(batch)
  ]
  for owner in owner_blocks:
    if owner.id is None or owner.resolver != COLLECTION:
      continue
    try:
      if owner.storage is not None:
        raise ValueError("storage-backed DAV collection")
      content = CollectionContent.model_validate_json(owner.content)
    except ValueError:
      invalid_owners.add(owner.id)
      continue
    if content.published:
      owners[owner.id] = content

  expected = "VADDRESSBOOK" if resolver == CONTACT else "VCALENDAR"
  by_resource: dict[int, list[int]] = defaultdict(list)
  for edge in edges:
    if edge.to_ in ids and (edge.from_ in owners or edge.from_ in invalid_owners):
      by_resource[edge.to_].append(edge.from_)
  eligible: dict[int, tuple[int, str]] = {}
  omitted = []
  for block_id in ids:
    candidates = by_resource[block_id]
    if not candidates or (collection is not None and collection not in candidates):
      continue
    if len(candidates) != 1 or candidates[0] in invalid_owners:
      omitted.append(block_id)
      continue
    owner_id = candidates[0]
    owner = owners[owner_id]
    if owner.props.get("tag") != expected:
      omitted.append(block_id)
      continue
    eligible[block_id] = (owner_id, owner.path)
  # Detached and off-collection resources are never loaded just because their
  # IDs fall into the candidate window.
  blocks = (
    [direct_block]
    if direct_block is not None and direct in eligible
    else await graph.blocks.get_many(tuple(eligible))
  )
  roots = {}
  for block in blocks:
    assert block.id is not None
    if block.storage is not None:
      omitted.append(block.id)
      continue
    owner_id, path = eligible[block.id]
    roots[block.id] = Root(block, owner_id, path)
  return RootPage(ids, roots, more, omitted)


async def contact_emails(
  graph: GraphUnitOfWork, roots: dict[int, Root]
) -> tuple[dict[int, list[str]], set[int]]:
  # Only EMAIL edges can lead to reads of semantic value Blocks. Do not
  # compose full vCards or resolve photo, media, note or URI attachments.
  links: dict[int, list[tuple[int, int]]] = defaultdict(list)
  invalid: set[int] = set()
  for relation in await graph.relations.get_outgoing_many(
    tuple(roots), content_prefix=PROPERTY_PREFIX
  ):
    try:
      property_link = PropertyLink.from_relation(relation.content)
    except ValueError:
      invalid.add(relation.from_)
      continue
    if property_link.name != "EMAIL":
      continue
    if (
      property_link.component is not None
      or property_link.alarm is not None
      or (property_link.representation != "text")
    ):
      invalid.add(relation.from_)
      continue
    links[relation.from_].append((property_link.position, relation.to_))

  target_ids = {target for fields in links.values() for _, target in fields}
  texts = {
    block.id: block.content
    for batch in batched(target_ids, 1000)
    for block in await graph.blocks.get_many(batch)
    if block.id is not None and block.storage is None and block.resolver == "core.text.v1"
  }
  emails = {}
  for block_id, fields in links.items():
    if len({position for position, _ in fields}) != len(fields) or any(
      target not in texts for _, target in fields
    ):
      invalid.add(block_id)
      continue
    emails[block_id] = [texts[target] for _, target in sorted(fields)]
  return emails, invalid


def document(root: Root) -> Any:
  content = GraphContent.model_validate_json(root.block.content)
  # The v2 remainder retains the native components and scheduling properties;
  # email links are queried separately. No attachment bodies are read here.
  try:
    return vobject.readOne(content.remainder, transform=False)
  except Exception:
    raise ValueError("invalid native DAV resource") from None


async def contacts(context: ProgramContext, args: Contacts) -> ContactPage:
  page = await candidate_page(
    context.graph,
    CONTACT,
    after=args.after,
    limit=args.limit,
    collection=args.collection,
    direct=args.contact,
  )
  emails, invalid = await contact_emails(context.graph, page.roots)
  records = []
  omitted = set(page.omitted) | invalid
  for block_id in page.ids:
    root = page.roots.get(block_id)
    if root is None or block_id in omitted:
      continue
    try:
      card = document(root)
      if card.name != "VCARD":
        raise ValueError("unexpected vCard remainder")
      names = [field.value for field in card.contents.get("fn", [])]
      if any(not isinstance(name, str) for name in names):
        raise ValueError("invalid contact display name")
      addresses = emails.get(block_id, [])
      inline = card.contents.get("email", [])
      if inline:
        if addresses or any(not isinstance(field.value, str) for field in inline):
          raise ValueError("ambiguous contact email representation")
        addresses = [field.value for field in inline]
      if args.name is not None and args.name not in map(normalized_name, names):
        continue
      if args.email is not None and args.email not in map(mailbox, addresses):
        continue
      records.append(
        ContactRecord(
          block=block_id,
          collection=root.collection,
          addressbook=root.path,
          name=names[0] if names else "",
          emails=addresses,
        )
      )
    except ValueError:
      # A damaged or manually modified root cannot establish identity facts.
      omitted.add(block_id)
  next_id = page.ids[-1] if page.more else None
  return ContactPage(
    contacts=records,
    next=next_id,
    complete=not next_id and not omitted,
    scanned=len(page.ids),
    omitted=sorted(omitted),
  )


def property_fact(component: Any, name: str) -> tuple[str | None, dict[str, list[str]]]:
  fields = component.contents.get(name, [])
  if not fields:
    return None, {}
  if len(fields) != 1 or not isinstance(fields[0].value, str):
    raise ValueError("ambiguous calendar property")
  return fields[0].value, fields[0].params


def invitation_facts(root: Root, addresses: set[str]) -> Iterator[InvitationRecord]:
  calendar = document(root)
  if calendar.name != "VCALENDAR":
    raise ValueError("unexpected calendar remainder")
  assert root.block.id is not None
  for component in calendar.components():
    if component.name not in CALENDAR_COMPONENTS:
      continue
    uid, _ = property_fact(component, "uid")
    recurrence_id, recurrence_id_params = property_fact(component, "recurrence-id")
    dtstart, dtstart_params = property_fact(component, "dtstart")
    if not uid:
      raise ValueError("missing calendar UID")
    for role in ("organizer", "attendee"):
      for field in component.contents.get(role, []):
        if not isinstance(field.value, str) or not field.value.lower().startswith(
          "mailto:"
        ):
          continue
        address = mailbox(field.value)
        if address is None or address not in addresses:
          continue
        partstats = field.params.get("PARTSTAT", [])
        if len(partstats) > 1:
          raise ValueError("ambiguous invitation PARTSTAT")
        summary, _ = property_fact(component, "summary")
        yield InvitationRecord(
          block=root.block.id,
          collection=root.collection,
          calendar=root.path,
          uid=uid,
          component=component.name,
          role=role,
          address=address,
          cal_address=field.value,
          partstat=partstats[0] if partstats else None,
          recurrence_id=recurrence_id,
          recurrence_id_params=recurrence_id_params,
          dtstart=dtstart,
          dtstart_params=dtstart_params,
          summary=summary,
        )


async def invitations(context: ProgramContext, args: Invitations) -> InvitationPage:
  cursor = args.after
  after = (cursor.block - 1 if cursor.offset else cursor.block) if cursor else None
  page = await candidate_page(
    context.graph,
    CALENDAR,
    after=after,
    limit=INVITATION_SCAN_LIMIT,
    collection=args.collection,
  )
  records: list[InvitationRecord] = []
  omitted = set()
  next_cursor = None
  scanned = 0
  addresses = set(args.addresses)
  for index, block_id in enumerate(page.ids):
    scanned += 1
    root = page.roots.get(block_id)
    if block_id in page.omitted:
      omitted.add(block_id)
    if root is None:
      continue
    offset = cursor.offset if cursor and cursor.block == block_id else 0
    remaining = args.limit - len(records)
    try:
      facts = list(
        islice(invitation_facts(root, addresses), offset, offset + remaining + 1)
      )
    except ValueError:
      omitted.add(block_id)
      continue
    records.extend(facts[:remaining])
    if len(facts) > remaining:
      next_cursor = InvitationCursor(block=block_id, offset=offset + remaining)
      break
    if len(records) == args.limit and (index + 1 < len(page.ids) or page.more):
      next_cursor = InvitationCursor(block=block_id)
      break
  if next_cursor is None and page.more:
    next_cursor = InvitationCursor(block=page.ids[-1])
  return InvitationPage(
    invitations=records,
    next=next_cursor,
    complete=next_cursor is None and not omitted,
    scanned=scanned,
    omitted=sorted(omitted),
  )


PROGRAM = ExtensionProgram(
  description="Read contact identities and invitation facts from active DAV collections.",
  guide="""Use caldav_contacts({"contact": block_id}) to resolve a contact Block, or query
by exact email (domain normalized, local case preserved) or case-insensitive Unicode-
normalized name. With no filter, page through active contacts. Pass optional collection
(addressbook Block ID), limit (1–100), and after (the preceding page's next value).
Use caldav_invitations({"addresses": ["person@example.invalid"]}) to find native organizer
and attendee properties of stored calendar components. Addresses are matched exactly
as email mailboxes, normalizing the domain while preserving local-part case. Pass optional
collection (calendar Block ID), limit (1–100), and after (the preceding page's next object).
DTSTART and RECURRENCE-ID retain wire values
and parameters; recurring exceptions appear separately. PARTSTAT is only the recorded
participant status, never evidence of actual attendance. Missing PARTSTAT remains null.
No recurrence expansion or inferred participation is performed.
Both queries return complete, next, scanned, and omitted. Pages can contain zero matches
and still have next: keep the same filters and follow it to continue. A nonempty omitted
list means that page could not establish facts for those Blocks. Detached and unpublished
resources are excluded. Block IDs can be used with authorized read_blocks for more detail.
""",
  functions=(
    Function(
      "contacts",
      "List or find active contact cards.",
      Contacts,
      TypeAdapter(ContactPage),
      contacts,
    ),
    Function(
      "invitations",
      "Find native calendar organizer and attendee facts.",
      Invitations,
      TypeAdapter(InvitationPage),
      invitations,
    ),
  ),
)
