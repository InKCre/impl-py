from __future__ import annotations

import json
import re
import typing

import pydantic

from app.business.source import SourceManager
from app.business.info_base.resolver import ResolverManager
from inkcre_core.business.source import SourceSearchHit, SourceSearchPage
from inkcre_core.business.source.search import SOURCE_SEARCH_INLINE_BYTES
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel
from app.schemas.source import SourceModel
from app.persistence.source.uow import SourceUnitOfWork
from libs.obsrv.main import get_logger

from .schema import (
  ArchiveContainsRelation,
  ArchiveMessageFact,
  CanonicalEmail,
  CanonicalEmailAddress,
  CanonicalMailFlag,
  CanonicalMailingList,
  CanonicalMailbox,
  CanonicalMimePart,
  ComponentRelation,
  ContainsRelation,
  EmbeddedReferenceRelation,
  MailboxFact,
  MessageContentFact,
  MessageFact,
  ParticipantRelation,
)
from .newsletter import (
  HTML_BODY_RESOLVERS,
  MAILING_LIST_RESOLVER,
  NEWSLETTER_HTML_RESOLVER,
  NEWSLETTER_TEXT_RESOLVER,
  TEXT_BODY_RESOLVERS,
)


LOGGER = get_logger().getChild(__name__)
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


async def _find_live_occurrences(
  uow: SourceUnitOfWork, mailbox_id: int, uid_validity: int, uids: set[int]
) -> dict[int, list[RelationModel]]:
  matches = await uow.graph.relations.find_json_field_many(
    "",
    "uid",
    {str(uid) for uid in uids},
    from_ids=(mailbox_id,),
  )
  occurrences: dict[int, list[RelationModel]] = {}
  for relation in matches:
    value = _json(relation.content)
    if (
      value is not None
      and value.get("type") == "contains"
      and value.get("uid_validity") == uid_validity
      and isinstance(uid := value.get("uid"), int)
    ):
      occurrences.setdefault(uid, []).append(relation)
  return occurrences


def _excerpt_around(text: str, needle: str, *, limit: int = 360) -> str:
  text = " ".join(text.split())
  if len(text) <= limit:
    return text
  position = text.casefold().find(needle.casefold())
  start = max(0, position - limit // 3) if position >= 0 else 0
  end = min(len(text), start + limit)
  if end == len(text):
    start = max(0, end - limit)
  return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _format_collected_excerpt(
  bodies: typing.Iterable[str],
  parts: typing.Iterable[str],
  current: str | None,
  needle: str,
) -> str | None:
  body_list = tuple(body for body in bodies if body)
  matching = next(
    (body for body in body_list if needle.casefold() in body.casefold()), None
  )
  excerpt = (
    _excerpt_around(matching or body_list[0], needle) if matching or body_list else current
  )
  part_list = tuple(parts)
  if part_list:
    suffix = "Parts: " + ", ".join(part_list)
    excerpt = f"{excerpt} | {suffix}" if excerpt else suffix
  return excerpt[:512] if excerpt else current


def _part_sort_key(part_id: str) -> tuple[int, ...]:
  try:
    return tuple(int(piece) for piece in part_id.split("."))
  except ValueError:
    return (2**63,)


async def _collected_excerpt(
  bodies: typing.Iterable[BlockModel],
  mime_parts: typing.Iterable[BlockModel],
  current: str | None,
  needle: str,
) -> str | None:
  """Read only direct, already-collected body and MIME children."""
  body_texts = []
  for body in bodies:
    try:
      value = await ResolverManager.get(body).get_text(materialize_missing=False)
    except Exception as error:
      LOGGER.warning(
        "Mail search omitted archived body block %s (%s)", body.id, type(error).__name__
      )
      continue
    if value:
      body_texts.append(value)
  parts: list[str] = []
  for part in mime_parts:
    try:
      metadata = CanonicalMimePart.model_validate_json(part.content)
    except (TypeError, ValueError):
      continue
    if metadata.filename:
      parts.append(f"{metadata.filename} [part {part.id}]")
  return _format_collected_excerpt(body_texts, parts, current, needle)


async def associate_collected_hits(
  uow: SourceUnitOfWork, source_block: int, page: SourceSearchPage, *, query: str
) -> SourceSearchPage:
  """Resolve exact IMAP occurrences within the searched Source, without creating Blocks."""
  if not page.hits:
    return page
  locator = page.hits[0].locator
  mailbox = locator["mailbox"]
  uid_validity = locator["uid_validity"]
  anchors = await uow.graph.relations.get_outgoing_blocks(
    (source_block,),
    "manages",
    target_field=((MAILBOX_RESOLVER,), "name", (str(mailbox),)),
  )
  mailbox_ids = {_persisted_id(block) for _, block in anchors}
  if len(mailbox_ids) != 1:
    return page
  occurrences = await _find_live_occurrences(
    uow,
    next(iter(mailbox_ids)),
    int(uid_validity),
    {int(hit.locator["uid"]) for hit in page.hits},
  )
  unique = {
    uid: relations[0].to_ for uid, relations in occurrences.items() if len(relations) == 1
  }
  email_blocks = {
    _persisted_id(block)
    for block in await uow.graph.blocks.get_many(tuple(set(unique.values())))
    if block.resolver == EMAIL_RESOLVER
  }
  outgoing = await uow.graph.relations.get_outgoing_many(tuple(email_blocks))
  components: dict[int, list[tuple[str, str, int]]] = {}
  component_ids: set[int] = set()
  for relation in outgoing:
    if relation.from_ not in email_blocks:
      continue
    value = _json(relation.content)
    if value is None:
      continue
    role = value.get("role")
    if role not in ("body", "attachment", "inline"):
      continue
    component_ids.add(relation.to_)
    components.setdefault(relation.from_, []).append(
      (str(role), str(value.get("part_id", "")), relation.to_)
    )
  component_blocks = {
    block.id: block
    for block in await uow.graph.blocks.get_many(tuple(component_ids))
    if block.id is not None
  }
  hits = []
  excerpts = []
  for hit in page.hits:
    excerpt = hit.excerpt
    block_id = unique.get(int(hit.locator["uid"]))
    if block_id is not None and block_id in email_blocks:
      body_ids = sorted(
        (
          (part_id, target)
          for role, part_id, target in components.get(block_id, ())
          if role == "body"
          and target in component_blocks
          and component_blocks[target].resolver in TEXT_BODY_RESOLVERS | HTML_BODY_RESOLVERS
        ),
        key=lambda item: _part_sort_key(item[0]),
      )
      mime_ids = [
        target
        for role, _part_id, target in components.get(block_id, ())
        if role in {"attachment", "inline"}
        and target in component_blocks
        and component_blocks[target].resolver == MIME_PART_RESOLVER
      ]
      excerpt = await _collected_excerpt(
        (component_blocks[target] for _part_id, target in body_ids),
        (component_blocks[target] for target in mime_ids),
        hit.excerpt,
        query,
      )
      hit = hit.model_copy(update={"block": block_id})
    hits.append(hit)
    excerpts.append(excerpt)
  return _enrich_page(page.model_copy(update={"hits": tuple(hits)}), excerpts)


def _enrich_page(page: SourceSearchPage, excerpts: list[str | None]) -> SourceSearchPage:
  """Spend only spare wire bytes. Never change the UID window after paging."""
  remaining = SOURCE_SEARCH_INLINE_BYTES - len(page.model_dump_json().encode())
  hits: list[SourceSearchHit] = []
  for hit, excerpt in zip(page.hits, excerpts, strict=True):
    if excerpt != hit.excerpt:
      enriched = hit.model_copy(update={"excerpt": excerpt})
      cost = len(enriched.model_dump_json().encode()) - len(hit.model_dump_json().encode())
      if cost <= remaining:
        remaining -= cost
        hit = enriched
    hits.append(hit)
  return page.model_copy(update={"hits": tuple(hits)})


class MailGraphReconciler:
  """Own Mail's linear reconciliation ladder and graph grammar."""

  def __init__(self, uow: SourceUnitOfWork, source_block: BlockModel):
    self.uow = uow
    self.source_block = source_block

  @classmethod
  async def for_source(cls, uow: SourceUnitOfWork, source: SourceModel):
    return cls(uow, await SourceManager.ensure_block_async(source, uow))

  async def ensure_mailbox(self, fact: MailboxFact) -> BlockModel:
    return await self.ensure_mailbox_anchor(fact.mailbox)

  async def ensure_mailbox_anchor(self, canonical_mailbox: CanonicalMailbox) -> BlockModel:
    source_block_id = _persisted_id(self.source_block)
    managed_relations = await self.uow.graph.relations.get(
      source_block_id, include_in=False, content="manages"
    )
    candidates = [
      block
      for relation in managed_relations
      if (block := await self.uow.graph.blocks.get(relation.to_)) is not None
      and block.resolver == MAILBOX_RESOLVER
    ]
    mailbox_id = canonical_mailbox.mailbox_id
    if mailbox_id is not None:
      matches = [
        block
        for block in candidates
        if (_json(block.content) or {}).get("mailbox_id") == mailbox_id
      ]
    else:
      matches = [
        block
        for block in candidates
        if (_json(block.content) or {}).get("mailbox_id") is None
        and (_json(block.content) or {}).get("name") == canonical_mailbox.name
      ]
    mailbox = (
      matches[0]
      if len(matches) == 1
      else await self.uow.graph.blocks.create(
        BlockForm(resolver=MAILBOX_RESOLVER, content=canonical_mailbox.model_dump_json()),
      )
    )
    canonical = canonical_mailbox.model_dump_json()
    if mailbox.content != canonical:
      mailbox.content = canonical
      await self.uow.graph.blocks.save(mailbox)
    await self.uow.graph.relations.fetchsert(
      RelationModel(
        from_=source_block_id,
        to_=_persisted_id(mailbox),
        content="manages",
      ),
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
        and "uid_validity" in value
        and value.get("uid_validity") != uid_validity
      ):
        if "flags" not in value:
          legacy_email_ids.add(relation.to_)
        await self.uow.graph.relations.remove(relation)
    if legacy_email_ids:
      await self._delete_legacy_tags(mailbox_id, legacy_email_ids)

  async def reconcile_message(
    self, mailbox: BlockModel, fact: MessageFact, *, organize: bool = False
  ) -> BlockModel:
    mailbox_id = _persisted_id(mailbox)
    email_block = await self._locate_email(mailbox_id, fact)
    new_email = email_block is None
    if email_block is None:
      email_block = await self.uow.graph.blocks.create(
        BlockForm(resolver=EMAIL_RESOLVER, content=fact.root.model_dump_json()),
      )
    else:
      await self._complete_email(email_block, fact.root)

    email_id = _persisted_id(email_block)
    existing_pair = await self.uow.graph.relations.get_outgoing_many(
      (mailbox_id,), to_ids=(email_id,)
    )
    for relation in existing_pair:
      if (_json(relation.content) or {}).get("type") == "contains":
        await self._replace_flags(relation, fact.flags)
        break
    else:
      contains = ContainsRelation(
        uid_validity=fact.uid_validity, uid=fact.uid, flags=_flag_snapshot(fact.flags)
      )
      await self.uow.graph.relations.create(mailbox_id, email_id, compact_json(contains))

    publication, _ = await self._reconcile_content(email_block, fact)
    if organize and new_email and publication is not None:
      from inkcre_core.business.organization.reference_policy import admit_archived_member

      await admit_archived_member(email_id, publication, uow=self.uow)
    return email_block

  async def reconcile_archive_message(
    self, mailbox: BlockModel, fact: ArchiveMessageFact
  ) -> tuple[BlockModel, dict[str, BlockModel] | None]:
    """Return existing archive membership or create the complete graph projection."""
    mailbox_id = _persisted_id(mailbox)
    managed = await self.uow.graph.relations.get(
      _persisted_id(self.source_block), include_in=False, content="manages"
    )
    mailbox_ids = {edge.to_ for edge in managed}
    occurrences = await self.uow.graph.relations.find_json_field_many(
      '{"archive_sha256":', "archive_sha256", (fact.archive_sha256,)
    )
    occurrences = [
      edge
      for edge in occurrences
      if edge.from_ in mailbox_ids and (_json(edge.content) or {}).get("type") == "contains"
    ]
    if occurrences:
      candidates = {edge.to_ for edge in occurrences}
      if len(candidates) != 1:
        raise ValueError("Archive digest refers to multiple Emails in this Source")
      email_block = await self.uow.graph.blocks.get(candidates.pop())
      if email_block is None or email_block.resolver != EMAIL_RESOLVER:
        raise ValueError("Archive occurrence does not point to an Email")
      memberships = [edge for edge in occurrences if edge.from_ == mailbox_id]
      if len(memberships) > 1:
        raise ValueError("Archive digest has multiple memberships in this Mailbox")
      if memberships:
        relation = memberships[0]
        membership = ArchiveContainsRelation.model_validate_json(relation.content)
        membership.flags = _flag_snapshot(fact.flags, membership.flags)
        content = compact_json(membership)
        if content != relation.content:
          relation.content = content
          await self.uow.graph.relations.save(relation)
      else:
        await self.uow.graph.relations.create(
          mailbox_id,
          _persisted_id(email_block),
          compact_json(
            ArchiveContainsRelation(
              archive_sha256=fact.archive_sha256, flags=_flag_snapshot(fact.flags)
            )
          ),
        )
      return email_block, None

    # Only a reference-only placeholder is safe to complete from a Message-ID.
    # A fully observed message with the same header can contain different bytes.
    candidates = await self._global_candidates("message_id", fact.root.message_id)
    stubs = []
    for candidate in candidates:
      canonical = CanonicalEmail.model_validate_json(candidate.content)
      if (
        canonical.subject is not None
        or canonical.authored_at is not None
        or canonical.email_id is not None
      ):
        continue
      incoming = await self.uow.graph.relations.get(
        _persisted_id(candidate), include_out=False
      )
      if not any(
        (_json(edge.content) or {}).get("type") == "contains" for edge in incoming
      ):
        stubs.append(candidate)
    email_block = (
      stubs[0]
      if len(candidates) == len(stubs) == 1
      else await self.uow.graph.blocks.create(
        BlockForm(resolver=EMAIL_RESOLVER, content=fact.root.model_dump_json())
      )
    )
    await self._complete_email(email_block, fact.root)
    await self.uow.graph.relations.create(
      mailbox_id,
      _persisted_id(email_block),
      compact_json(
        ArchiveContainsRelation(
          archive_sha256=fact.archive_sha256, flags=_flag_snapshot(fact.flags)
        )
      ),
    )
    _, parts = await self._reconcile_content(email_block, fact)
    return email_block, parts

  async def _reconcile_content(
    self, email_block: BlockModel, fact: MessageContentFact
  ) -> tuple[int | None, dict[str, BlockModel]]:
    publication = await self._reconcile_mailing_list(email_block, fact)
    part_blocks, html_bodies = await self._reconcile_components(
      email_block, fact, as_newsletter=publication is not None
    )
    await self._reconcile_participants(email_block, fact)
    await self._reconcile_references(email_block, fact)
    await self._reconcile_embedded_references(html_bodies, part_blocks)
    return publication, part_blocks

  async def _reconcile_mailing_list(
    self, email_block: BlockModel, fact: MessageContentFact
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
        from_=_persisted_id(publication),
        to_=_persisted_id(email_block),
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
    target = await self._occurrence_relation(_persisted_id(mailbox), uid_validity, uid)
    if target is None:
      return False
    email = await self.uow.graph.blocks.get(target.to_)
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
    target = await self._occurrence_relation(mailbox_id, uid_validity, uid)
    if target is None:
      return False
    if "flags" not in json.loads(target.content):
      await self._delete_legacy_tags(mailbox_id, {target.to_})
    await self.uow.graph.relations.remove(target)
    return True

  async def _replace_flags(self, relation: RelationModel, flags: tuple[str, ...]) -> None:
    membership = ContainsRelation.model_validate_json(relation.content)
    if "flags" not in membership.model_fields_set:
      await self._delete_legacy_tags(relation.from_, {relation.to_})
    membership.flags = _flag_snapshot(flags, membership.flags)
    content = compact_json(membership)
    if content != relation.content:
      relation.content = content
      await self.uow.graph.relations.save(relation)

  async def _delete_legacy_tags(self, mailbox_id: int, email_ids: set[int]) -> None:
    """Retire only Mail-owned applications. Keep Flag Blocks and user references."""
    relations = self.uow.graph.relations
    owned = {
      edge.to_
      for edge, block in await relations.get_outgoing_blocks((mailbox_id,), "has")
      if block.resolver == MAIL_FLAG_RESOLVER
    }
    owners = await relations.get_for_endpoints(owned, contents=("has",))
    owned.difference_update(edge.to_ for edge in owners if edge.from_ != mailbox_id)
    for tag in await relations.get_outgoing_many(owned, to_ids=email_ids, content="tags"):
      await relations.remove(tag)

  async def _locate_email(self, mailbox_id: int, fact: MessageFact) -> BlockModel | None:
    exact = await self._email_by_locator(mailbox_id, fact.uid_validity, fact.uid)
    if exact is not None:
      return exact if self._identity_compatible(exact, fact.root) else None

    scoped = (
      await self._source_scoped_candidates("email_id", fact.root.email_id)
      if fact.root.email_id
      else []
    )
    selected = await self._select_candidate(scoped, mailbox_id, fact, strong=True)
    if selected is not None:
      return selected

    message_candidates = (
      await self._global_candidates("message_id", fact.root.message_id)
      if fact.root.message_id
      else []
    )
    return await self._select_candidate(message_candidates, mailbox_id, fact, strong=False)

  async def _select_candidate(
    self,
    candidates: list[BlockModel],
    mailbox_id: int,
    fact: MessageFact,
    *,
    strong: bool,
  ) -> BlockModel | None:
    compatible = [
      candidate
      for candidate in candidates
      if self._identity_compatible(candidate, fact.root)
      and not await self._has_other_uid_in_mailbox(
        mailbox_id,
        _persisted_id(candidate),
        fact.uid_validity,
        fact.uid,
      )
      and (strong or await self._message_id_reuse_safe(candidate, fact))
    ]
    return compatible[0] if len(compatible) == 1 else None

  async def _message_id_reuse_safe(self, candidate: BlockModel, fact: MessageFact) -> bool:
    candidate_id = _persisted_id(candidate)
    incoming = await self.uow.graph.relations.get(candidate_id, include_out=False)
    if any(
      "archive_sha256" in value
      for relation in incoming
      if (value := _json(relation.content)) is not None
    ):
      return False
    if not fact.mime_parts:
      return True
    if any(
      value.get("type") == "contains"
      for relation in incoming
      if (value := _json(relation.content)) is not None
    ):
      return False
    value = CanonicalEmail.model_validate_json(candidate.content)
    return value.email_id is None and value.subject is None and value.authored_at is None

  def _identity_compatible(self, block: BlockModel, root: CanonicalEmail) -> bool:
    current = CanonicalEmail.model_validate_json(block.content)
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

  async def _occurrence_relation(
    self,
    mailbox_id: int,
    uid_validity: int,
    uid: int,
  ) -> RelationModel | None:
    occurrences = await _find_live_occurrences(self.uow, mailbox_id, uid_validity, {uid})
    matches = occurrences.get(uid, [])
    return matches[0] if len(matches) == 1 else None

  async def _email_by_locator(
    self,
    mailbox_id: int,
    uid_validity: int,
    uid: int,
  ) -> BlockModel | None:
    relation = await self._occurrence_relation(mailbox_id, uid_validity, uid)
    if relation is None:
      return None
    block = await self.uow.graph.blocks.get(relation.to_)
    return block if block is not None and block.resolver == EMAIL_RESOLVER else None

  async def _has_other_uid_in_mailbox(
    self,
    mailbox_id: int,
    email_id: int,
    uid_validity: int,
    uid: int,
  ) -> bool:
    relations = await self.uow.graph.relations.get_outgoing_many(
      (mailbox_id,), to_ids=(email_id,)
    )
    return any(
      value.get("type") == "contains"
      and (value.get("uid_validity"), value.get("uid")) != (uid_validity, uid)
      for relation in relations
      if (value := _json(relation.content)) is not None
    )

  async def _global_candidates(self, field: str, value: str | None) -> list[BlockModel]:
    if value is None:
      return []
    return list(await self.uow.graph.blocks.find_json_field(EMAIL_RESOLVER, field, value))

  async def _source_scoped_candidates(self, field: str, value: str) -> list[BlockModel]:
    source_block_id = _persisted_id(self.source_block)
    mailbox_ids = [
      r.to_
      for r in await self.uow.graph.relations.get(
        source_block_id, include_in=False, content="manages"
      )
    ]
    if not mailbox_ids:
      return []
    email_ids = [
      r.to_ for r in await self.uow.graph.relations.get_outgoing_many(mailbox_ids)
    ]
    if not email_ids:
      return []
    return list(
      await self.uow.graph.blocks.find_json_field(
        EMAIL_RESOLVER, field, value, block_ids=email_ids
      )
    )

  async def _reconcile_components(
    self,
    email_block: BlockModel,
    fact: MessageContentFact,
    *,
    as_newsletter: bool,
  ) -> tuple[dict[str, BlockModel], list[tuple[BlockModel, str]]]:
    email_id = _persisted_id(email_block)
    existing = await self.uow.graph.relations.get(email_id, include_in=False)
    by_part_id = {
      str(value["part_id"]): relation
      for relation in existing
      if (value := _json(relation.content))
      and value.get("role") in {"body", "attachment", "inline"}
      and "part_id" in value
    }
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
      block = (
        await self.uow.graph.blocks.get(relation.to_) if relation is not None else None
      )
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
        await self.uow.graph.relations.fetchsert(
          RelationModel(
            from_=email_id,
            to_=_persisted_id(block),
            content=component,
          ),
        )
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
      block = (
        await self.uow.graph.blocks.get(relation.to_) if relation is not None else None
      )
      content = part.metadata.model_dump_json()
      if block is None or block.resolver != MIME_PART_RESOLVER:
        block = await self.uow.graph.blocks.create(
          BlockForm(resolver=MIME_PART_RESOLVER, content=content),
        )
        await self.uow.graph.relations.fetchsert(
          RelationModel(
            from_=email_id,
            to_=_persisted_id(block),
            content=compact_json(ComponentRelation(role=part.role, part_id=part.part_id)),
          ),
        )
      elif block.content != content:
        block.content = content
        await self.uow.graph.blocks.save(block)
      part_blocks[part.part_id] = block
    return part_blocks, html_bodies

  async def _reconcile_participants(
    self, email_block: BlockModel, fact: MessageContentFact
  ) -> None:
    email_id = _persisted_id(email_block)
    existing = await self.uow.graph.relations.get(email_id, include_in=False)
    for relation in existing:
      value = _json(relation.content)
      if value and value.get("role") in {
        "from",
        "sender",
        "reply_to",
        "to",
        "cc",
        "bcc",
      }:
        await self.uow.graph.relations.remove(relation)
    for participant in fact.participants:
      address_content = CanonicalEmailAddress(address=participant.address)
      matches = await self.uow.graph.blocks.find_json_field(
        EMAIL_ADDRESS_RESOLVER, "address", participant.address
      )
      address_block = (
        matches[0]
        if len(matches) == 1
        else await self.uow.graph.blocks.create(
          BlockForm(
            resolver=EMAIL_ADDRESS_RESOLVER,
            content=address_content.model_dump_json(),
          ),
        )
      )
      relation = ParticipantRelation(
        role=participant.role,
        order=participant.order,
        display_name=participant.display_name,
      )
      await self.uow.graph.relations.fetchsert(
        RelationModel(
          from_=email_id,
          to_=_persisted_id(address_block),
          content=compact_json(relation),
        ),
      )

  async def _reconcile_references(
    self, email_block: BlockModel, fact: MessageContentFact
  ) -> None:
    email_id = _persisted_id(email_block)
    existing = await self.uow.graph.relations.get(email_id, include_in=False)
    for relation in existing:
      if relation.content.startswith("parent:") or relation.content.startswith(
        "reference:"
      ):
        await self.uow.graph.relations.remove(relation)
    for prefix, message_ids in (
      ("parent", fact.in_reply_to),
      ("reference", fact.references),
    ):
      for order, message_id in enumerate(message_ids):
        candidates = await self._global_candidates("message_id", message_id)
        target = (
          candidates[0]
          if len(candidates) == 1
          else await self.uow.graph.blocks.create(
            BlockForm(
              resolver=EMAIL_RESOLVER,
              content=CanonicalEmail(message_id=message_id).model_dump_json(),
            ),
          )
        )
        await self.uow.graph.relations.fetchsert(
          RelationModel(
            from_=email_id,
            to_=_persisted_id(target),
            content=f"{prefix}:{order}",
          ),
        )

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
            from_=html_id,
            to_=_persisted_id(target),
            content=compact_json(EmbeddedReferenceRelation(reference=reference)),
          ),
        )
