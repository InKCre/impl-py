from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import json
import re
import typing

import pydantic

from app.business.source import SourceManager
from app.business.info_base.resolver import ResolverManager
from inkcre_core.business.source import SourceSearchPage
from app.schemas.info_base import BlockForm, BlockModel, row_id
from app.schemas.info_base.relation import RelationCreateForm, RelationModel
from app.schemas.source import SourceModel
from app.persistence.source.uow import SourceUnitOfWork
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from libs.obsrv.main import get_logger

from .schema import (
  CanonicalEmail,
  CanonicalEmailAddress,
  CanonicalMailFlag,
  CanonicalMailingList,
  ArchiveContainsRelation,
  ArchiveMessageFact,
  CanonicalMailbox,
  CanonicalMimePart,
  ComponentRelation,
  ContainsRelation,
  EmbeddedReferenceRelation,
  MailboxFact,
  MessageContentFact,
  MessageFact,
  ParticipantRelation,
  PARTICIPANT_ROLES,
)
from .newsletter import (
  BODY_RESOLVERS,
  TEXT_BODY_RESOLVERS,
  HTML_BODY_RESOLVERS,
  MAILING_LIST_RESOLVER,
  HTML_RESOLVER as HTML_RESOLVER,
  TEXT_RESOLVER as TEXT_RESOLVER,
)


LOGGER = get_logger().getChild(__name__)
EMAIL_RESOLVER = "extensions.mail.email.v1"
MAILBOX_RESOLVER = "extensions.mail.mailbox.v1"
EMAIL_ADDRESS_RESOLVER = "extensions.mail.email_address.v1"
MAIL_FLAG_RESOLVER = "extensions.mail.flag.v1"
MIME_PART_RESOLVER = "extensions.mail.mime_part.v1"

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


def _json(content: str) -> dict[str, typing.Any] | None:
  try:
    value = json.loads(content)
  except (TypeError, json.JSONDecodeError):
    return None
  return value if isinstance(value, dict) else None


def _membership(edge: RelationModel) -> dict[str, object] | None:
  """Only a contains relation establishes a mailbox occurrence."""
  value = _json(edge.content)
  return value if value and value.get("type") == "contains" else None


def _is_anchor(block: BlockModel) -> bool:
  root = CanonicalEmail.model_validate_json(block.content)
  return root.email_id is None and root.subject is None and root.authored_at is None


def _embedded_links(
  html: list[tuple[int, str]], parts: typing.Iterable[tuple[int, CanonicalMimePart]]
) -> typing.Iterator[RelationModel]:
  labels: dict[str, int] = {}
  for target, metadata in parts:
    if metadata.content_id:
      labels[f"cid:{metadata.content_id.casefold()}"] = target
    if metadata.content_location:
      labels[metadata.content_location] = target
  for source, text in html:
    for match in _HTML_REFERENCE.finditer(text):
      reference = match[1]
      target = labels.get(reference.casefold()) or labels.get(reference)
      if target is not None:
        yield RelationModel(
          from_block_id=source,
          to_block_id=target,
          content=compact_json(EmbeddedReferenceRelation(reference=reference)),
        )


async def locked_lists(graph: GraphUnitOfWork, identity: str) -> tuple[BlockModel, ...]:
  """All sources share a publisher's list, even before the first row exists."""
  await graph.blocks.acquire_transaction_lock(f"{MAILING_LIST_RESOLVER}:{identity}")
  return await graph.blocks.find_json_field(
    MAILING_LIST_RESOLVER, "list_id", identity, lock=True
  )


async def published_emails(
  graph: GraphUnitOfWork, lists: tuple[BlockModel, ...]
) -> dict[int, BlockModel]:
  links = await graph.relations.get_outgoing_many(
    [row_id(row) for row in lists], content="publishes"
  )
  blocks = await graph.blocks.get_many({link.to_block_id for link in links})
  return {row_id(block): block for block in blocks if block.resolver == EMAIL_RESOLVER}


async def _occurrences(
  graph: GraphUnitOfWork,
  mailbox_id: int,
  uid_validity: int,
  selection: tuple[tuple[int, int], ...],
) -> dict[int, list[RelationModel]]:
  repo = graph.relations
  matches: dict[int, list[RelationModel]] = defaultdict(list)
  for row in await repo.outgoing_integer_candidates(mailbox_id, "uid", selection):
    value = _membership(row)
    if not value or value.get("uid_validity") != uid_validity:
      continue
    uid = value.get("uid")
    # Count legacy numeric equivalents as well: a second match forbids deletion.
    if isinstance(uid, int) or isinstance(uid, float) and uid.is_integer():
      matches[int(uid)].append(row)
  return matches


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
  mailbox_ids = {row_id(block) for _, block in anchors}
  if len(mailbox_ids) != 1:
    return page
  occurrences = await _occurrences(
    uow.graph,
    next(iter(mailbox_ids)),
    int(uid_validity),
    tuple((uid, uid) for uid in {int(hit.locator["uid"]) for hit in page.hits}),
  )
  unique = {
    uid: relations[0].to_block_id
    for uid, relations in occurrences.items()
    if len(relations) == 1
  }
  email_blocks = {
    row_id(block)
    for block in await uow.graph.blocks.get_many(tuple(set(unique.values())))
    if block.resolver == EMAIL_RESOLVER
  }
  outgoing = await uow.graph.relations.get_outgoing_many(tuple(email_blocks))
  components: dict[int, list[tuple[str, str, int]]] = defaultdict(list)
  for relation in outgoing:
    value = _json(relation.content)
    if value and (role := value.get("role")) in ("body", "attachment", "inline"):
      components[relation.from_block_id].append(
        (role, str(value.get("part_id", "")), relation.to_block_id)
      )
  component_ids = {target for entries in components.values() for _, _, target in entries}
  component_blocks = {
    row_id(block): block for block in await uow.graph.blocks.get_many(component_ids)
  }
  hits = []
  for hit in page.hits:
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
      hit = hit.model_copy(update={"block": block_id, "excerpt": excerpt})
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

  async def ensure_mailbox_anchor(self, anchor: CanonicalMailbox) -> BlockModel:
    source_block_id = row_id(self.source_block)
    matches: list[BlockModel] = []
    for _, block in await self.uow.graph.relations.related_blocks(
      source_block_id, "manages"
    ):
      if block is None or block.resolver != MAILBOX_RESOLVER:
        continue
      stored = _json(block.content) or {}
      if stored.get("mailbox_id") == anchor.mailbox_id and (
        anchor.mailbox_id is not None or stored.get("name") == anchor.name
      ):
        matches.append(block)

    canonical = anchor.model_dump_json()
    if len(matches) == 1:
      mailbox = matches[0]
      if mailbox.content != canonical:
        mailbox.content = canonical
        await self.uow.graph.blocks.save(mailbox)
      return mailbox

    mailbox = await self.uow.graph.blocks.create(
      BlockForm(resolver=MAILBOX_RESOLVER, content=canonical)
    )
    await self.uow.graph.relations.create(source_block_id, row_id(mailbox), "manages")
    return mailbox

  async def clear_stale_epoch(self, mailbox_id: int, uid_validity: int) -> None:
    """Remove locators and their scoped flag applications from an invalid epoch."""
    relations = await self.uow.graph.relations.get(mailbox_id, include_in=False)
    await self._remove(
      mailbox_id,
      [
        r
        for r in relations
        if (value := _membership(r))
        and "uid_validity" in value
        and value["uid_validity"] != uid_validity
      ],
    )

  async def _remove(self, mailbox_id: int, targets: list[RelationModel]) -> None:
    legacy = {r.to_block_id for r in targets if "flags" not in json.loads(r.content)}
    if legacy:
      await self._delete_legacy_tags(mailbox_id, legacy)
    await self.uow.graph.relations.delete_many([row_id(r) for r in targets])

  async def reconcile_message(
    self, mailbox: BlockModel, fact: MessageFact, *, organize: bool = False
  ) -> BlockModel:
    mailbox_id = row_id(mailbox)
    found = await _occurrences(
      self.uow.graph, mailbox_id, fact.uid_validity, ((fact.uid, fact.uid),)
    )
    matches = found.get(fact.uid)
    if matches:
      targets = {edge.to_block_id for edge in matches}
      if len(targets) != 1:
        raise ValueError("Mailbox UID identifies more than one Email")
      (target,) = targets
      email = await self.uow.graph.blocks.get(target, lock=True)
      if email is None or email.resolver != EMAIL_RESOLVER:
        raise ValueError("Mailbox UID does not identify an Email")
      if await self._conflicts(email, fact.root):
        raise ValueError("Mail identity changed for the same mailbox UID")
    else:
      email = await self._locate_email(mailbox_id, fact.root)

    if email is None:
      email, new_email = await self._start_email(fact.root)
    else:
      new_email = False
      await self._complete_email(email, fact.root)

    email_id = row_id(email)
    if not matches:
      contains = ContainsRelation(
        uid_validity=fact.uid_validity, uid=fact.uid, flags=_flag_snapshot(fact.flags)
      )
      await self.uow.graph.relations.create(mailbox_id, email_id, compact_json(contains))
    elif len(matches) == 1:
      await self._replace_flags(mailbox_id, [(matches[0], fact.flags)])

    publication, _ = await self._reconcile_content(email, fact)
    if organize and new_email and publication is not None:
      from inkcre_core.business.organization.reference_policy import admit_archived_member

      await admit_archived_member(email_id, publication, uow=self.uow)
    return email

  async def reconcile_archive_message(
    self, mailbox: BlockModel, fact: ArchiveMessageFact
  ) -> tuple[BlockModel, dict[str, BlockModel] | None]:
    """An archive digest identifies bytes within one source, independently of IMAP."""
    graph = self.uow.graph
    mailbox_id = row_id(mailbox)
    managed = await self._managed_mailboxes()
    edges = await graph.relations.find_json_field_many(
      '{"archive_sha256":', "archive_sha256", (fact.archive_sha256,)
    )
    occurrences = [e for e in edges if e.from_block_id in managed and _membership(e)]
    parts = None
    if occurrences:
      targets = {e.to_block_id for e in occurrences}
      if len(targets) != 1:
        raise ValueError("Archive digest refers to multiple Emails in this Source")
      email = await graph.blocks.get(targets.pop(), lock=True)
      if email is None or email.resolver != EMAIL_RESOLVER:
        raise ValueError("Archive occurrence does not point to an Email")
      current = [e for e in occurrences if e.from_block_id == mailbox_id]
      if len(current) > 1:
        raise ValueError("Archive digest has multiple memberships in this Mailbox")
      if current:
        edge = current[0]
        membership = ArchiveContainsRelation.model_validate_json(edge.content)
        membership.flags = _flag_snapshot(fact.flags, membership.flags)
        edge.content = compact_json(membership)
        return email, None
    else:
      email, _ = await self._start_email(fact.root)
      _, parts = await self._reconcile_content(email, fact)
    membership = ArchiveContainsRelation(
      archive_sha256=fact.archive_sha256, flags=_flag_snapshot(fact.flags)
    )
    await graph.relations.create(mailbox_id, row_id(email), compact_json(membership))
    return email, parts

  async def _start_email(self, root: CanonicalEmail) -> tuple[BlockModel, bool]:
    """Message-ID can complete an empty reference, never another delivery."""
    graph = self.uow.graph
    if root.message_id:
      matches = await graph.blocks.find_json_field(
        EMAIL_RESOLVER, "message_id", root.message_id, lock=True
      )
      anchors = {row_id(block): block for block in matches if _is_anchor(block)}

      def exclude_delivered(edge: RelationModel) -> None:
        # A message can lose its last mailbox and still own archived content.
        anchors.pop(edge.from_block_id, None)
        if edge.to_block_id in anchors and _membership(edge):
          anchors.pop(edge.to_block_id)

      await graph.relations.scan_for_endpoints(tuple(anchors), visit=exclude_delivered)
      if len(anchors) == 1:
        (email,) = anchors.values()
        email.content = root.model_dump_json()
        return email, False
    email = await graph.blocks.create(
      BlockForm(resolver=EMAIL_RESOLVER, content=root.model_dump_json())
    )
    return email, True

  async def _reconcile_content(
    self, email: BlockModel, fact: MessageContentFact
  ) -> tuple[int | None, dict[str, BlockModel]]:
    email_id = row_id(email)
    publication = await self._reconcile_mailing_list(email, fact)
    outgoing = await self.uow.graph.relations.get(email_id, include_in=False)
    parts, embedded = await self._reconcile_components(
      email_id, fact, outgoing, as_newsletter=publication is not None
    )
    await self._reconcile_headers(email_id, fact, outgoing)
    for relation in embedded:
      await self.uow.graph.relations.fetchsert(relation)
    return publication, parts

  async def _reconcile_mailing_list(
    self, email_block: BlockModel, fact: MessageContentFact
  ) -> int | None:
    if fact.mailing_list is None:
      return None
    matches = await locked_lists(self.uow.graph, fact.mailing_list.list_id)
    publication = (
      matches[0]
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
        from_block_id=row_id(publication),
        to_block_id=row_id(email_block),
        content="publishes",
      )
    )
    if CanonicalMailingList.model_validate_json(publication.content).as_newsletter:
      return row_id(publication)
    return None

  async def reconcile_flag_change(
    self,
    mailbox: BlockModel,
    uid_validity: int,
    uid: int,
    flags: tuple[str, ...],
  ) -> bool:
    changed, _ = await self.reconcile_delta(row_id(mailbox), uid_validity, {uid: flags}, ())
    return bool(changed)

  async def reconcile_delta(
    self,
    mailbox_id: int,
    uid_validity: int,
    flags: dict[int, tuple[str, ...]],
    removed: tuple[tuple[int, int], ...],
  ) -> tuple[int, int]:
    """Ambiguous UIDs never authorize a write. Bound work by local occurrences."""
    ranges = (*removed, *((uid, uid) for uid in flags))
    matches = await _occurrences(self.uow.graph, mailbox_id, uid_validity, ranges)
    unique = {uid: rows[0] for uid, rows in matches.items() if len(rows) == 1}
    targets = {unique[uid].to_block_id for uid in flags.keys() & unique.keys()}
    emails = await self.uow.graph.blocks.metadata(targets)
    updates = [
      (edge, observed)
      for uid, observed in flags.items()
      if (edge := unique.get(uid))
      and (email := emails.get(edge.to_block_id))
      and email.resolver == EMAIL_RESOLVER
    ]
    await self._replace_flags(mailbox_id, updates)

    # Intersect only local UIDs. Even overlapping ranges visit each match once.
    vanished = []
    if removed:
      uids = sorted(unique)
      end = 0
      for lo, hi in sorted(removed):
        start = bisect_left(uids, lo, end)
        end = bisect_right(uids, hi, start)
        vanished.extend(unique[uid] for uid in uids[start:end])
      await self._remove(mailbox_id, vanished)
    return len(updates), len(vanished)

  async def _replace_flags(
    self, mailbox_id: int, updates: list[tuple[RelationModel, tuple[str, ...]]]
  ) -> None:
    legacy = set()
    for relation, flags in updates:
      membership = ContainsRelation.model_validate_json(relation.content)
      if "flags" not in membership.model_fields_set:
        legacy.add(relation.to_block_id)
      membership.flags = _flag_snapshot(flags, membership.flags)
      # The UoW flushes all changed membership rows together.
      relation.content = compact_json(membership)
    if legacy:
      await self._delete_legacy_tags(mailbox_id, legacy)

  async def _delete_legacy_tags(self, mailbox_id: int, email_ids: set[int]) -> None:
    """Retire only Mail-owned applications. Keep Flag Blocks and user references."""
    relations = self.uow.graph.relations
    owned = {
      row_id(block)
      for _, block in await relations.related_blocks(mailbox_id, "has")
      if block is not None and block.resolver == MAIL_FLAG_RESOLVER
    }
    owners = await relations.get_for_endpoints(owned, contents=("has",))
    owned.difference_update(
      edge.to_block_id for edge in owners if edge.from_block_id != mailbox_id
    )
    for tag in await relations.get_outgoing_many(owned, to_ids=email_ids, content="tags"):
      await relations.remove(tag)

  async def _locate_email(self, mailbox_id: int, root: CanonicalEmail) -> BlockModel | None:
    """Only a unique provider ID in this source can join two mailboxes."""
    if not root.email_id:
      return None
    rows = await self.uow.graph.blocks.find_json_field(
      EMAIL_RESOLVER, "email_id", root.email_id
    )
    if not rows:
      return None
    managed = await self._managed_mailboxes()
    owners = await self._email_owners([row_id(row) for row in rows])
    eligible = [
      row
      for row in rows
      if (boxes := owners[row_id(row)]) and mailbox_id not in boxes and boxes <= managed
    ]
    if len(eligible) != 1 or await self._conflicts(eligible[0], root):
      return None
    return eligible[0]

  async def _managed_mailboxes(self) -> set[int]:
    managed = await self.uow.graph.relations.get(
      row_id(self.source_block), include_in=False, content="manages"
    )
    return {edge.to_block_id for edge in managed}

  async def _email_owners(self, ids: typing.Collection[int]) -> dict[int, set[int]]:
    owners = {key: set[int]() for key in ids}

    def visit(edge: RelationModel) -> None:
      if _membership(edge):
        owners[edge.to_block_id].add(edge.from_block_id)

    await self.uow.graph.relations.scan_for_endpoints(ids, visit=visit, endpoint="to")
    return owners

  async def _conflicts(self, block: BlockModel, root: CanonicalEmail) -> bool:
    current = CanonicalEmail.model_validate_json(block.content)
    if current.message_id and root.message_id and current.message_id != root.message_id:
      return True
    if not current.email_id or not root.email_id or current.email_id == root.email_id:
      return False
    # A shared Message-ID does not give different accounts a shared EMAILID namespace.
    key = row_id(block)
    mailboxes = (await self._email_owners((key,)))[key]
    return bool(mailboxes) and mailboxes <= await self._managed_mailboxes()

  async def _complete_email(self, block: BlockModel, root: CanonicalEmail) -> None:
    current = CanonicalEmail.model_validate_json(block.content)
    merged = CanonicalEmail(
      message_id=current.message_id or root.message_id,
      email_id=current.email_id or root.email_id,
      subject=current.subject if current.subject is not None else root.subject,
      authored_at=current.authored_at or root.authored_at,
    )
    content = merged.model_dump_json()
    if block.content != content:
      block.content = content
      await self.uow.graph.blocks.save(block)

  async def _reconcile_components(
    self,
    email_id: int,
    fact: MessageContentFact,
    existing: tuple[RelationModel, ...],
    *,
    as_newsletter: bool,
  ) -> tuple[dict[str, BlockModel], typing.Iterator[RelationModel]]:
    graph = self.uow.graph
    components = (*fact.bodies, *fact.mime_parts)
    by_part_id = {
      str(value["part_id"]): relation
      for relation in existing
      if (value := _json(relation.content))
      and value.get("role") in {"body", "attachment", "inline"}
      and "part_id" in value
    }
    targets = {
      edge.to_block_id for part in components if (edge := by_part_id.get(part.part_id))
    }
    blocks = await graph.blocks.get_many_indexed(targets)

    def previous(part_id: str) -> BlockModel | None:
      edge = by_part_id.get(part_id)
      return blocks.get(edge.to_block_id) if edge else None

    async def attach(resolver: str, content: str, relation: str) -> BlockModel:
      block = await graph.blocks.create(BlockForm(resolver=resolver, content=content))
      await graph.relations.create(email_id, row_id(block), relation)
      return block

    html: list[tuple[int, str]] = []
    for body in fact.bodies:
      compatible = BODY_RESOLVERS[body.media_type]
      normal, newsletter = compatible
      resolver = newsletter if as_newsletter else normal
      block = previous(body.part_id)
      if block is None:
        edge = ComponentRelation(
          role="body", part_id=body.part_id, alternative_groups=body.alternative_groups
        )
        block = await attach(resolver, body.content, compact_json(edge))
      elif block.resolver not in compatible:
        continue
      elif fact.mailing_list is not None and block.resolver != resolver:
        # A historical body can gain a list reader without replacing its bytes.
        block.resolver = resolver
        await graph.blocks.save(block)
      if body.media_type == "text/html" and block.storage is None:
        html.append((row_id(block), block.content))

    parts: dict[str, BlockModel] = {}
    for part in fact.mime_parts:
      block = previous(part.part_id)
      if block is None:
        relation = ComponentRelation(role=part.role, part_id=part.part_id)
        block = await attach(
          MIME_PART_RESOLVER, part.metadata.model_dump_json(), compact_json(relation)
        )
      if block.resolver == MIME_PART_RESOLVER:
        parts[part.part_id] = block

    targets_by_part = (
      (row_id(block), CanonicalMimePart.model_validate_json(block.content))
      for block in parts.values()
    )
    return parts, _embedded_links(html, targets_by_part)

  async def _reconcile_headers(
    self, email_id: int, fact: MessageContentFact, outgoing: tuple[RelationModel, ...]
  ) -> None:
    """Fill missing occurrences. A replay cannot withdraw or retarget a header."""
    present = {edge.content for edge in outgoing}
    slots = {
      (value["role"], value["order"])
      for content in present
      if (value := _json(content))
      and value.get("role") in PARTICIPANT_ROLES
      and isinstance(value.get("order"), int)
    }
    participants: dict[str, list[str]] = defaultdict(list)
    for p in fact.participants:
      if (p.role, p.order) not in slots:
        link = ParticipantRelation(role=p.role, order=p.order, display_name=p.display_name)
        participants[p.address].append(compact_json(link))
    references: dict[str, list[str]] = defaultdict(list)
    for prefix, ids in (("parent", fact.in_reply_to), ("reference", fact.references)):
      for order, message_id in enumerate(ids):
        content = f"{prefix}:{order}"
        if content not in present:
          references[message_id].append(content)

    for resolver, field, pending in (
      (EMAIL_ADDRESS_RESOLVER, "address", participants),
      (EMAIL_RESOLVER, "message_id", references),
    ):
      if pending:
        links = await self._new_links(email_id, resolver, field, pending)
        await self.uow.graph.relations.create_many(links)

  async def _new_links(
    self, email_id: int, resolver: str, field: str, pending: dict[str, list[str]]
  ) -> list[RelationCreateForm]:
    blocks = self.uow.graph.blocks
    candidates: dict[str, list[int]] = defaultdict(list)
    for block in await blocks.find_json_field_many((resolver,), field, pending):
      key = (_json(block.content) or {}).get(field)
      if isinstance(key, str):
        candidates[key].append(row_id(block))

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
      (row_id(block), contents) for block, (_, contents) in zip(created, new, strict=True)
    )
    return [
      RelationCreateForm(from_block_id=email_id, to_block_id=target, content=content)
      for target, contents in resolved
      for content in contents
    ]
