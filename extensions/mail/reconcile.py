from __future__ import annotations

from collections import defaultdict
import json
import re
import typing

import pydantic

from app.business.source import SourceManager
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationCreateForm, RelationModel
from app.schemas.source import SourceModel
from app.persistence.source.uow import SourceUnitOfWork

from .schema import (
  CanonicalEmail,
  CanonicalEmailAddress,
  CanonicalMailFlag,
  CanonicalMailingList,
  ComponentRelation,
  ContainsRelation,
  EmbeddedReferenceRelation,
  MailboxFact,
  MessageFact,
  ParticipantRelation,
  PARTICIPANT_ROLES,
)
from .newsletter import (
  HTML_BODY_RESOLVERS,
  MAILING_LIST_RESOLVER,
  NEWSLETTER_HTML_RESOLVER,
  NEWSLETTER_TEXT_RESOLVER,
  TEXT_BODY_RESOLVERS,
)


EMAIL_RESOLVER = "extensions.mail.email.v1"
MAILBOX_RESOLVER = "extensions.mail.mailbox.v1"
EMAIL_ADDRESS_RESOLVER = "extensions.mail.email_address.v1"
MAIL_FLAG_RESOLVER = "extensions.mail.flag.v1"
MIME_PART_RESOLVER = "extensions.mail.mime_part.v1"
TEXT_RESOLVER = "core.text.v1"
HTML_RESOLVER = "core.html.v1"

_HTML_REFERENCE = re.compile(
  r"(?:src|href)\s*=\s*['\"]\s*([^'\"\s>]+)",
  re.IGNORECASE,
)

_SYSTEM_FLAGS = {
  "\\Seen": "The message has been read.",
  "\\Answered": "The message has been answered.",
  "\\Flagged": "The message is marked for special attention.",
  "\\Deleted": "The message is marked for removal from this mailbox.",
  "\\Draft": "The message is a draft.",
}


def _flag_snapshot(
  flags: tuple[str, ...], previous: tuple[CanonicalMailFlag, ...] = ()
) -> tuple[CanonicalMailFlag, ...]:
  names = {flag.name.lower(): flag.name for flag in previous}
  names.update((name.lower(), name) for name in _SYSTEM_FLAGS)
  snapshot: dict[str, CanonicalMailFlag] = {}
  for observed in flags:
    key = observed.lower()
    if key != "\\recent" and key not in snapshot:
      name = names.get(key, observed)
      snapshot[key] = CanonicalMailFlag(name=name, description=_SYSTEM_FLAGS.get(name))
  return tuple(snapshot[key] for key in sorted(snapshot))


def compact_json(value: pydantic.BaseModel | dict[str, typing.Any]) -> str:
  payload = (
    value.model_dump(mode="json") if isinstance(value, pydantic.BaseModel) else value
  )
  return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _persisted_id(block: BlockModel) -> int:
  if block.id is None:  # pragma: no cover - database invariant
    raise RuntimeError("Persisted Block has no ID")
  return block.id


def _json(content: str) -> dict[str, typing.Any] | None:
  try:
    value = json.loads(content)
  except (TypeError, json.JSONDecodeError):
    return None
  return value if isinstance(value, dict) else None


class MailGraphReconciler:
  """Own Mail's linear reconciliation ladder and graph grammar."""

  def __init__(self, uow: SourceUnitOfWork, source_block: BlockModel):
    self.uow = uow
    self.source_block = source_block

  @classmethod
  async def for_source(cls, uow: SourceUnitOfWork, source: SourceModel):
    return cls(uow, await SourceManager.ensure_block_async(source, uow))

  async def _targets(self, source: int, content: str) -> tuple[BlockModel | None, ...]:
    graph = self.uow.graph
    if hasattr(graph.relations, "outgoing_targets"):
      return await graph.relations.outgoing_targets(source, content)
    # Older hosts expose edges and blocks separately. Keep repeated edges.
    edges = await graph.relations.get_outgoing_many((source,), content=content)
    blocks = await graph.blocks.get_many({edge.to_block_id for edge in edges})
    by_id = {b.id: b for b in blocks}
    return tuple(by_id.get(edge.to_block_id) for edge in edges)

  async def ensure_mailbox(self, fact: MailboxFact) -> BlockModel:
    source_block_id = _persisted_id(self.source_block)
    matches: list[BlockModel] = []
    for block in await self._targets(source_block_id, "manages"):
      if block is None or block.resolver != MAILBOX_RESOLVER:
        continue
      stored = _json(block.content) or {}
      if stored.get("mailbox_id") == fact.mailbox.mailbox_id and (
        fact.mailbox.mailbox_id is not None or stored.get("name") == fact.mailbox.name
      ):
        matches.append(block)

    canonical = fact.mailbox.model_dump_json()
    if len(matches) == 1:
      mailbox = matches[0]
      if mailbox.content != canonical:
        mailbox.content = canonical
        await self.uow.graph.blocks.save(mailbox)
      return mailbox

    mailbox = await self.uow.graph.blocks.create(
      BlockForm(resolver=MAILBOX_RESOLVER, content=canonical)
    )
    await self.uow.graph.relations.create(
      source_block_id, _persisted_id(mailbox), "manages"
    )
    return mailbox

  async def clear_stale_epoch(self, mailbox_id: int, uid_validity: int) -> None:
    """Remove locators and their scoped flag applications from an invalid epoch."""
    relations = await self.uow.graph.relations.get(mailbox_id, include_in=False)
    legacy_email_ids: set[int] = set()
    for relation in relations:
      value = _json(relation.content)
      if (
        value
        and value.get("type") == "contains"
        and value.get("uid_validity") != uid_validity
      ):
        if "flags" not in value:
          legacy_email_ids.add(relation.to_block_id)
        await self.uow.graph.relations.remove(relation)
    if legacy_email_ids:
      await self._delete_legacy_tags(mailbox_id, legacy_email_ids)

  async def reconcile_message(
    self, mailbox: BlockModel, fact: MessageFact, *, organize: bool = False
  ) -> BlockModel:
    mailbox_id = _persisted_id(mailbox)
    matches = await self._occurrences(mailbox_id, fact.uid_validity, fact.uid)
    email = None
    if len(matches) == 1:
      email = await self.uow.graph.blocks.get(matches[0].to_block_id, lock=True)
    if email is None or email.resolver != EMAIL_RESOLVER:
      email = await self._locate_email(mailbox_id, fact)
    elif not self._identity_compatible(email, fact.root):
      email = None

    new_email = email is None
    if email is None:
      email = await self.uow.graph.blocks.create(
        BlockForm(resolver=EMAIL_RESOLVER, content=fact.root.model_dump_json())
      )
    else:
      await self._complete_email(email, fact.root)

    email_id = _persisted_id(email)
    membership = next((edge for edge in matches if edge.to_block_id == email_id), None)
    if membership is None:
      contains = ContainsRelation(
        uid_validity=fact.uid_validity, uid=fact.uid, flags=_flag_snapshot(fact.flags)
      )
      await self.uow.graph.relations.create(mailbox_id, email_id, compact_json(contains))
    else:
      await self._replace_flags(membership, fact.flags)

    publication = await self._reconcile_mailing_list(email, fact)
    outgoing = await self.uow.graph.relations.get(email_id, include_in=False)
    part_blocks, html_bodies = await self._reconcile_components(
      email_id, fact, outgoing, as_newsletter=publication is not None
    )
    await self._reconcile_headers(email_id, fact, outgoing)
    await self._reconcile_embedded_references(html_bodies, part_blocks)
    if organize and new_email and publication is not None:
      from inkcre_core.business.organization.reference_policy import admit_archived_member

      await admit_archived_member(email_id, publication, uow=self.uow)
    return email

  async def _reconcile_mailing_list(
    self, email_block: BlockModel, fact: MessageFact
  ) -> int | None:
    if fact.mailing_list is None:
      return None
    matches = await self.uow.graph.blocks.find_json_field(
      MAILING_LIST_RESOLVER, "list_id", fact.mailing_list.list_id
    )
    publication = (
      min(matches, key=_persisted_id)
      if matches
      else await self.uow.graph.blocks.create(
        BlockForm(
          resolver=MAILING_LIST_RESOLVER,
          content=fact.mailing_list.model_dump_json(exclude_defaults=True),
        )
      )
    )
    await self.uow.graph.relations.fetchsert(
      RelationModel(
        from_block_id=_persisted_id(publication),
        to_block_id=_persisted_id(email_block),
        content="publishes",
      )
    )
    if CanonicalMailingList.model_validate_json(publication.content).as_newsletter:
      return _persisted_id(publication)
    return None

  async def reconcile_flag_change(
    self,
    mailbox: BlockModel,
    uid_validity: int,
    uid: int,
    flags: tuple[str, ...],
  ) -> bool:
    matches = await self._occurrences(_persisted_id(mailbox), uid_validity, uid)
    if len(matches) != 1:
      return False
    [target] = matches
    email = await self.uow.graph.blocks.get(target.to_block_id)
    if email is None or email.resolver != EMAIL_RESOLVER:
      return False
    await self._replace_flags(target, flags)
    return True

  async def remove_occurrence(
    self,
    mailbox: BlockModel,
    uid_validity: int,
    uid: int,
  ) -> bool:
    mailbox_id = _persisted_id(mailbox)
    matches = await self._occurrences(mailbox_id, uid_validity, uid)
    if len(matches) != 1:
      return False
    [target] = matches
    if "flags" not in json.loads(target.content):
      await self._delete_legacy_tags(mailbox_id, {target.to_block_id})
    await self.uow.graph.relations.remove(target)
    return True

  async def _replace_flags(self, relation: RelationModel, flags: tuple[str, ...]) -> None:
    membership = ContainsRelation.model_validate_json(relation.content)
    if "flags" not in membership.model_fields_set:
      await self._delete_legacy_tags(relation.from_block_id, {relation.to_block_id})
    membership.flags = _flag_snapshot(flags, membership.flags)
    content = compact_json(membership)
    if content != relation.content:
      relation.content = content
      await self.uow.graph.relations.save(relation)

  async def _delete_legacy_tags(self, mailbox_id: int, email_ids: set[int]) -> None:
    """Retire only Mail-owned applications. Keep Flag Blocks and user references."""
    relations = self.uow.graph.relations
    owned = {
      _persisted_id(block)
      for block in await self._targets(mailbox_id, "has")
      if block is not None and block.resolver == MAIL_FLAG_RESOLVER
    }
    owners = await relations.get_for_endpoints(owned, contents=("has",))
    owned.difference_update(
      edge.to_block_id for edge in owners if edge.from_block_id != mailbox_id
    )
    for tag in await relations.get_outgoing_many(owned, to_ids=email_ids, content="tags"):
      await relations.remove(tag)

  async def _locate_email(self, mailbox_id: int, fact: MessageFact) -> BlockModel | None:
    scoped = (
      await self._source_scoped_candidates(fact.root.email_id) if fact.root.email_id else []
    )
    selected = await self._select_candidate(scoped, mailbox_id, fact, strong=True)
    if selected is not None:
      return selected

    message_candidates = (
      await self.uow.graph.blocks.find_json_field(
        EMAIL_RESOLVER, "message_id", fact.root.message_id
      )
      if fact.root.message_id
      else []
    )
    return await self._select_candidate(message_candidates, mailbox_id, fact, strong=False)

  async def _select_candidate(
    self,
    candidates: typing.Sequence[BlockModel],
    mailbox_id: int,
    fact: MessageFact,
    *,
    strong: bool,
  ) -> BlockModel | None:
    anchors_only = not strong and bool(fact.mime_parts)
    eligible = {
      _persisted_id(candidate): candidate
      for candidate in candidates
      if self._identity_compatible(candidate, fact.root, anchors_only=anchors_only)
    }
    if not eligible:
      return None

    relations = self.uow.graph.relations
    if anchors_only:
      # A MIME part must not inherit another occurrence's materialization source.
      cursor = None
      while eligible:
        page = await relations.get_endpoint_page(
          tuple(eligible), endpoint="to", cursor=cursor, limit=256
        )
        for edge in page:
          if (_json(edge.content) or {}).get("type") == "contains":
            eligible.pop(edge.to_block_id, None)
        if len(page) < 256:
          break
        cursor = page[-1].id
    else:
      for edge in await relations.get_outgoing_many((mailbox_id,), to_ids=tuple(eligible)):
        value = _json(edge.content)
        if (
          value
          and value.get("type") == "contains"
          and (value.get("uid_validity"), value.get("uid")) != (fact.uid_validity, fact.uid)
        ):
          eligible.pop(edge.to_block_id, None)
    return next(iter(eligible.values())) if len(eligible) == 1 else None

  def _identity_compatible(
    self, block: BlockModel, root: CanonicalEmail, *, anchors_only: bool = False
  ) -> bool:
    current = CanonicalEmail.model_validate_json(block.content)
    if anchors_only and (
      current.email_id is not None
      or current.subject is not None
      or current.authored_at is not None
    ):
      return False
    return all(
      previous is None or incoming is None or previous == incoming
      for previous, incoming in (
        (current.message_id, root.message_id),
        (current.email_id, root.email_id),
      )
    )

  async def _complete_email(self, block: BlockModel, root: CanonicalEmail) -> None:
    current = CanonicalEmail.model_validate_json(block.content)
    merged = CanonicalEmail(
      message_id=current.message_id or root.message_id,
      email_id=current.email_id or root.email_id,
      subject=root.subject if root.subject is not None else current.subject,
      authored_at=(
        root.authored_at if root.authored_at is not None else current.authored_at
      ),
    )
    content = merged.model_dump_json()
    if block.content != content:
      block.content = content
      await self.uow.graph.blocks.save(block)

  async def _occurrences(
    self,
    mailbox_id: int,
    uid_validity: int,
    uid: int,
  ) -> list[RelationModel]:
    repo = self.uow.graph.relations
    relations = (
      await repo.outgoing_integer_candidates(mailbox_id, "uid", uid)
      if hasattr(repo, "outgoing_integer_candidates")
      else await repo.get(mailbox_id, include_in=False)
    )
    return [
      relation
      for relation in relations
      if (value := _json(relation.content))
      and value.get("type") == "contains"
      and value.get("uid_validity") == uid_validity
      and value.get("uid") == uid
    ]

  async def _source_scoped_candidates(self, email_id: str) -> list[BlockModel]:
    graph = self.uow.graph
    candidates = await graph.blocks.find_json_field_many(
      (EMAIL_RESOLVER,), "email_id", (email_id,)
    )
    if not candidates:
      return []
    managed = await graph.relations.get(
      _persisted_id(self.source_block), include_in=False, content="manages"
    )
    memberships = await graph.relations.get_outgoing_many(
      {edge.to_block_id for edge in managed}, to_ids=[_persisted_id(c) for c in candidates]
    )
    scoped = {edge.to_block_id for edge in memberships}
    return [c for c in candidates if c.id in scoped]

  async def _reconcile_components(
    self,
    email_id: int,
    fact: MessageFact,
    existing: tuple[RelationModel, ...],
    *,
    as_newsletter: bool,
  ) -> tuple[dict[str, BlockModel], list[tuple[BlockModel, str]]]:
    by_part_id = {
      str(value["part_id"]): relation
      for relation in existing
      if (value := _json(relation.content))
      and value.get("role") in {"body", "attachment", "inline"}
      and "part_id" in value
    }
    part_ids = {part.part_id for part in (*fact.bodies, *fact.mime_parts)}
    targets = {r.to_block_id for key, r in by_part_id.items() if key in part_ids}
    blocks = {b.id: b for b in await self.uow.graph.blocks.get_many(targets)}
    part_blocks: dict[str, BlockModel] = {}
    html_bodies: list[tuple[BlockModel, str]] = []
    for body in fact.bodies:
      resolver = TEXT_RESOLVER if body.media_type == "text/plain" else HTML_RESOLVER
      if as_newsletter:
        resolver = (
          NEWSLETTER_TEXT_RESOLVER
          if body.media_type == "text/plain"
          else NEWSLETTER_HTML_RESOLVER
        )
      relation = by_part_id.get(body.part_id)
      block = blocks.get(relation.to_block_id) if relation is not None else None
      component = compact_json(
        ComponentRelation(
          role="body",
          part_id=body.part_id,
          alternative_groups=body.alternative_groups,
        )
      )
      compatible = (
        TEXT_BODY_RESOLVERS if body.media_type == "text/plain" else HTML_BODY_RESOLVERS
      )
      if block is None or block.resolver not in compatible:
        block = await self.uow.graph.blocks.create(
          BlockForm(resolver=resolver, content=body.content),
        )
        await self.uow.graph.relations.create(email_id, _persisted_id(block), component)
      elif (
        block.content != body.content
        or block.storage is not None
        or (fact.mailing_list is not None and block.resolver != resolver)
      ):
        block.storage = None
        block.content = body.content
        block.resolver = resolver
        await self.uow.graph.blocks.save(block)
      if relation is not None and relation.content != component:
        relation.content = component
        await self.uow.graph.relations.save(relation)
      part_blocks[body.part_id] = block
      if resolver in HTML_BODY_RESOLVERS:
        html_bodies.append((block, body.content))

    for part in fact.mime_parts:
      relation = by_part_id.get(part.part_id)
      block = blocks.get(relation.to_block_id) if relation is not None else None
      content = part.metadata.model_dump_json()
      if block is None or block.resolver != MIME_PART_RESOLVER:
        block = await self.uow.graph.blocks.create(
          BlockForm(resolver=MIME_PART_RESOLVER, content=content),
        )
        await self.uow.graph.relations.create(
          email_id,
          _persisted_id(block),
          compact_json(ComponentRelation(role=part.role, part_id=part.part_id)),
        )
      elif block.content != content:
        block.content = content
        await self.uow.graph.blocks.save(block)
      part_blocks[part.part_id] = block
    return part_blocks, html_bodies

  async def _reconcile_headers(
    self, email_id: int, fact: MessageFact, outgoing: tuple[RelationModel, ...]
  ) -> None:
    graph = self.uow.graph
    participants = {
      (
        compact_json(
          ParticipantRelation(role=p.role, order=p.order, display_name=p.display_name)
        ),
        p.address,
      ): None
      for p in fact.participants
    }
    references = {
      (f"{prefix}:{order}", message_id): None
      for prefix, ids in (("parent", fact.in_reply_to), ("reference", fact.references))
      for order, message_id in enumerate(ids)
    }
    # Only Mail-owned header edges can become stale. An exact existing
    # occurrence is stronger evidence than a globally ambiguous identifier.
    stale: set[int] = set()
    linked: dict[str, dict[int, int]] = defaultdict(dict)
    for edge in outgoing:
      if edge.id is not None and (
        edge.content.startswith(("parent:", "reference:"))
        or (_json(edge.content) or {}).get("role") in PARTICIPANT_ROLES
      ):
        stale.add(edge.id)
        linked[edge.content].setdefault(edge.to_block_id, edge.id)

    target_ids = {target for ids in linked.values() for target in ids}
    targets = {b.id: b for b in await graph.blocks.get_many(target_ids)}
    additions: list[RelationCreateForm] = []
    for resolver, field, desired in (
      (EMAIL_ADDRESS_RESOLVER, "address", participants),
      (EMAIL_RESOLVER, "message_id", references),
    ):
      pending: dict[str, list[str]] = defaultdict(list)
      for content, key in desired:
        matches = [
          edge_id
          for target, edge_id in linked[content].items()
          if (block := targets.get(target)) is not None
          and block.resolver == resolver
          and (_json(block.content) or {}).get(field) == key
        ]
        if len(matches) == 1:
          stale.remove(matches[0])
        else:
          pending[key].append(content)
      if pending:
        additions.extend(await self._new_links(email_id, resolver, field, pending))

    await graph.relations.delete_many(stale)
    await graph.relations.create_many(additions)

  async def _new_links(
    self, email_id: int, resolver: str, field: str, pending: dict[str, list[str]]
  ) -> list[RelationCreateForm]:
    blocks = self.uow.graph.blocks
    candidates: dict[str, list[int]] = defaultdict(list)
    for block in await blocks.find_json_field_many((resolver,), field, pending):
      key = (_json(block.content) or {}).get(field)
      if isinstance(key, str):
        candidates[key].append(_persisted_id(block))

    resolved: list[tuple[int, list[str]]] = []
    new: list[tuple[str, list[str]]] = []
    for key, contents in pending.items():
      match candidates[key]:
        case [target]:
          resolved.append((target, contents))
        case []:
          new.append((key, contents))
        case _:
          # An ambiguous identifier needs a separate anchor per occurrence.
          new.extend((key, [content]) for content in contents)

    created = await blocks.create_many(
      BlockForm(
        resolver=resolver,
        content=(
          CanonicalEmailAddress(address=key)
          if field == "address"
          else CanonicalEmail(message_id=key)
        ).model_dump_json(),
      )
      for key, _ in new
    )
    resolved.extend(
      (_persisted_id(block), contents)
      for block, (_, contents) in zip(created, new, strict=True)
    )
    return [
      RelationCreateForm(from_block_id=email_id, to_block_id=target, content=content)
      for target, contents in resolved
      for content in contents
    ]

  async def _reconcile_embedded_references(
    self,
    html_bodies: list[tuple[BlockModel, str]],
    parts: dict[str, BlockModel],
  ) -> None:
    labeled_parts: dict[str, BlockModel] = {}
    for block in parts.values():
      if block.resolver != MIME_PART_RESOLVER:
        continue
      value = _json(block.content) or {}
      content_id = value.get("content_id")
      location = value.get("content_location")
      if content_id:
        labeled_parts[f"cid:{str(content_id).casefold()}"] = block
      if location:
        labeled_parts[str(location)] = block
    for html_block, source in html_bodies:
      html_id = _persisted_id(html_block)
      for reference in _HTML_REFERENCE.findall(source):
        target = labeled_parts.get(reference.casefold()) or labeled_parts.get(reference)
        if target is None:
          continue
        await self.uow.graph.relations.fetchsert(
          RelationModel(
            from_block_id=html_id,
            to_block_id=_persisted_id(target),
            content=compact_json(EmbeddedReferenceRelation(reference=reference)),
          ),
        )
