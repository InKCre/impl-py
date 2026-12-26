"""Explicit identity decisions. Source records and their histories stay independent."""

from datetime import date
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel

PERSON = "extensions.people.person.v1"
LINK = "extensions.people.identity.v1:"
# Only a known, independently addressable identity can be confirmed. A message,
# plain-text email property or a conversation ID is not such an identity.
CONTACTS = {"extensions.caldav.contact.v2"}
IDENTITIES = {
  "extensions.mail.email_address.v1",
  "extensions.github.account.v1",
  "extensions.bilibili.user.v1",
  "extensions.twitter.user.v1",
}

type ID = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
type Name = Annotated[
  str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class Input(BaseModel):
  model_config = ConfigDict(extra="forbid")


class Find(Input):
  name: Name


class Person(Find):
  # An explicit creation key distinguishes retries from two people with the same name.
  key: UUID


class PersonKey(Input):
  person: ID


class Matches(Input):
  people: list[ID]


class Get(PersonKey):
  on: date | None = None


class Decision(Input):
  basis: Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
  ]
  since: date | None = None
  until: date | None = None

  @model_validator(mode="after")
  def check_interval(self) -> Self:
    if self.since is not None and self.until is not None and self.until <= self.since:
      raise ValueError("until must be later than since")
    return self


class Confirm(Decision, PersonKey):
  identity: ID


class Revoke(PersonKey):
  relation: ID


class Link(Decision):
  kind: Literal["uses", "describes"]


class Binding(Link):
  relation: ID
  identity: ID
  resolver: str


class Profile(PersonKey):
  name: str
  bindings: list[Binding]


class Conflict(ValueError):
  """Expected business rejection, safe to show to the caller."""


def saved_id(row: BlockModel | RelationModel) -> int:
  assert row.id is not None
  return row.id


async def find(graph: GraphUnitOfWork, args: Find) -> Matches:
  matches = await graph.blocks.find_json_field_many((PERSON,), "name", (args.name,))
  return Matches(people=[saved_id(row) for row in matches])


async def create(graph: GraphUnitOfWork, person: Person) -> int:
  key = str(person.key)
  await graph.blocks.acquire_transaction_lock(f"{PERSON}:{key}")
  matches = await graph.blocks.find_json_field(PERSON, "key", key)
  if matches:
    if len(matches) != 1 or Person.model_validate_json(matches[0].content) != person:
      raise Conflict("Creation key already in use. Check the existing person.")
    return saved_id(matches[0])
  block = await graph.blocks.create(
    BlockForm(resolver=PERSON, content=person.model_dump_json())
  )
  return saved_id(block)


async def _person(graph: GraphUnitOfWork, identity: int, *, lock: bool = False) -> Person:
  block = await graph.blocks.get(identity, lock=lock)
  if block is None or block.resolver != PERSON:
    raise Conflict("Person not found.")
  return Person.model_validate_json(block.content)


async def confirm(graph: GraphUnitOfWork, args: Confirm) -> int:
  await _person(graph, args.person, lock=True)
  target = await graph.blocks.get(args.identity)
  if target is None or target.resolver not in CONTACTS | IDENTITIES:
    raise Conflict("Expected a contact card or a supported source identity.")
  card = target.resolver in CONTACTS
  source, dest = (args.identity, args.person) if card else (args.person, args.identity)
  decision = Link(
    kind="describes" if card else "uses",
    basis=args.basis,
    since=args.since,
    until=args.until,
  )
  existing = await graph.relations.get_outgoing_many(
    (source,), to_ids=(dest,), content_prefix=LINK
  )
  for row in existing:
    previous = Link.model_validate_json(row.content.removeprefix(LINK))
    if previous == decision:
      return saved_id(row)
    if not (
      (previous.until and decision.since and previous.until <= decision.since)
      or (decision.until and previous.since and decision.until <= previous.since)
    ):
      raise Conflict("Overlapping decision for this pair. Check it before revoking.")
  return saved_id(
    await graph.relations.create(source, dest, LINK + decision.model_dump_json())
  )


async def get(graph: GraphUnitOfWork, query: Get) -> Profile:
  person = query.person
  record = await _person(graph, person)
  rows = [row for row in await graph.relations.get(person) if row.content.startswith(LINK)]
  targets = {row.to_ if row.from_ == person else row.from_ for row in rows}
  kinds = {block.id: block.resolver for block in await graph.blocks.get_many(targets)}
  bindings = []
  for row in sorted(rows, key=saved_id):
    link = Link.model_validate_json(row.content.removeprefix(LINK))
    if query.on is not None and (
      (link.since is not None and query.on < link.since)
      or (link.until is not None and query.on >= link.until)
    ):
      continue
    identity = row.from_ if link.kind == "describes" else row.to_
    bindings.append(
      Binding(
        **link.model_dump(),
        relation=saved_id(row),
        identity=identity,
        resolver=kinds[identity],
      )
    )
  return Profile(person=person, name=record.name, bindings=bindings)


async def revoke(graph: GraphUnitOfWork, args: Revoke) -> bool:
  await _person(graph, args.person, lock=True)
  rows = await graph.relations.get_many((args.relation,))
  if not rows:
    return False
  row = rows[0]
  if not row.content.startswith(LINK) or args.person not in (row.from_, row.to_):
    raise Conflict("This is not an identity decision for this person.")
  return await graph.relations.delete(args.relation)
