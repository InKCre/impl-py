from __future__ import annotations

import asyncio
import typing

from bs4 import BeautifulSoup
from pydantic import BaseModel

from inkcre_core.context import execution_scope
from app.business.info_base.services import BlockService
from app.business.info_base.commands import get_related_block
from app.business.info_base.resolver import (
  DocumentResolver,
  Resolver,
  ResolverManager,
  TextProjectionContext,
)
from app.business.info_base.resolver.inspection import detect_media_type
from app.business.info_base.resolver.label import format_label
from app.business.info_base.resolver.html import HTMLResolver
from app.business.info_base.resolver.text import TextResolver
from app.business.source.config import resolve_writable_storage_async
from app.persistence.source.uow import source_uow
from app.persistence.info_base.uow import graph_uow
from app.schemas.info_base import BlockForm, BlockModel, RelationModel, row_id
from app.schemas.source import SourceModel

from inkcre_core.business.info_base.resolver.references import MaterialReference

from .adapter import MailAdapterError, create_mail_adapter, decode_part, decode_transfer
from .reconcile import (
  EMAIL_ADDRESS_RESOLVER,
  EMAIL_RESOLVER,
  HTML_RESOLVER,
  MAILBOX_RESOLVER,
  MAIL_FLAG_RESOLVER,
  MIME_PART_RESOLVER,
  TEXT_RESOLVER,
  _json,
  published_emails,
)
from .schema import (
  CanonicalEmail,
  CanonicalEmailAddress,
  CanonicalMailbox,
  MailboxFact,
  CanonicalMailFlag,
  CanonicalMailingList,
  CanonicalMimePart,
  MailSourceConfig,
  MailSourceState,
  PARTICIPANT_ROLES,
  SolvedBlock,
  MimeHeader,
  SolvedBody,
  SolvedEmail,
  LinkedBlock,
  SolvedMimePart,
  ComponentRelation,
)
from .newsletter import (
  HTML_BODY_RESOLVERS,
  TEXT_BODY_RESOLVERS,
  MAILING_LIST_RESOLVER,
  NEWSLETTER_HTML_RESOLVER,
  NEWSLETTER_TEXT_RESOLVER,
  clean_newsletter_html,
  clean_newsletter_text,
)


class MailMaterializationUnavailable(RuntimeError):
  """No exact live remote occurrence can supply the requested MIME content."""


def _email_reference(block: BlockModel) -> SolvedBlock:
  return SolvedBlock(
    block=block, solved_content=CanonicalEmail.model_validate_json(block.content)
  )


async def _solve_block(block: BlockModel, *, refresh: bool) -> SolvedBlock:
  solved = await ResolverManager.get(block).get_solved_content(
    refresh=refresh, materialize_missing=False
  )
  return SolvedBlock(block=block, solved_content=solved)


class _Body(typing.NamedTuple):
  block: BlockModel
  relation: ComponentRelation
  newsletter: bool

  def reader(self):
    if self.block.resolver in HTML_BODY_RESOLVERS:
      return (NewsletterHTMLResolver if self.newsletter else HTMLResolver)(self.block)
    return (NewsletterTextResolver if self.newsletter else TextResolver)(self.block)


def reading_bodies[T: _Body | SolvedBody](bodies: typing.Iterable[T]) -> list[T]:
  ordered = sorted(
    bodies, key=lambda body: tuple(map(int, body.relation.part_id.split(".")))
  )
  preferred: dict[str, str] = {}
  for body in ordered:
    for group in body.relation.alternative_groups or ():
      depth = 0 if group == "root" else len(group.split("."))
      branch = body.relation.part_id.split(".")[depth]
      if group not in preferred or body.block.resolver in HTML_BODY_RESOLVERS:
        preferred[group] = branch
  return [
    body
    for body in ordered
    if all(
      body.relation.part_id.split(".")[0 if group == "root" else len(group.split("."))]
      == preferred[group]
      for group in body.relation.alternative_groups or ()
    )
  ]


class NewsletterHTMLResolver(HTMLResolver, rso_type=NEWSLETTER_HTML_RESOLVER):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=False) -> str:
    source = await super()._get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return await asyncio.to_thread(clean_newsletter_html, source)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = False,
  ) -> str:
    if context != "lexical":
      return await super().get_text(
        context=context, refresh=refresh, materialize_missing=materialize_missing
      )
    source = await self.get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return await asyncio.to_thread(
      lambda: " ".join(
        BeautifulSoup(source, "html.parser").get_text(" ", strip=True).split()
      )
    )


class NewsletterTextResolver(TextResolver, rso_type=NEWSLETTER_TEXT_RESOLVER):
  draft_description = None
  draft_input_model = None

  async def _get_solved_content(self, *, refresh=False, materialize_missing=False) -> str:
    source = await super()._get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return clean_newsletter_text(source)


class MailingListResolver(
  DocumentResolver[CanonicalMailingList, str], rso_type=MAILING_LIST_RESOLVER
):
  def text_from(self, root: CanonicalMailingList) -> str:
    return "\n".join(
      value for value in (root.display_name, root.name, root.list_id) if value
    )

  def label_from(self, root: CanonicalMailingList) -> str:
    return format_label("mailing list", root.display_name or root.name or root.list_id)

  async def read_issues(self) -> tuple[SolvedBlock, ...]:
    """List saved issue headers across all sources with this List-ID."""
    root = await self.get_solved_content()
    async with graph_uow(repeatable_read=True) as uow:
      publications = await uow.blocks.find_json_field(
        MAILING_LIST_RESOLVER, "list_id", root.list_id
      )
      issues = await published_emails(uow, publications)
    return tuple(_email_reference(issue) for issue in issues.values())


class _Link(typing.NamedTuple):
  edge: RelationModel
  block: BlockModel
  value: dict[str, object]


def _header_order(link: _Link) -> tuple[int, int]:
  edge, _, value = link
  if edge.content.startswith(("parent:", "reference:")):
    try:
      return (0, int(edge.content.partition(":")[2]))
    except ValueError:
      return (0, 0)
  role, order = value.get("role"), value.get("order")
  if role in PARTICIPANT_ROLES and isinstance(order, int):
    return (PARTICIPANT_ROLES.index(role), order)
  return (0, 0)


class EmailResolver(
  Resolver[CanonicalEmail | SolvedEmail, str],
  rso_type=EMAIL_RESOLVER,
):
  lexical_parts = {
    **{kind: ({"role": "body"}, 0) for kind in TEXT_BODY_RESOLVERS},
    **{kind: ({"role": "body"}, 1) for kind in HTML_BODY_RESOLVERS},
  }

  async def _parts(
    self, *, refresh: bool, bodies_only: bool = False
  ) -> tuple[list[_Body], list[SolvedBlock], list[_Link]]:
    edges = await self.get_relations(refresh=refresh)
    links: list[tuple[RelationModel, int, dict[str, object]]] = []
    for edge in edges:
      value = _json(edge.content) or {}
      if value.get("type") == "material reference":
        continue
      if bodies_only and not (
        (edge.from_block_id == self.block_id and value.get("role") == "body")
        or (edge.to_block_id == self.block_id and edge.content == "publishes")
      ):
        continue
      other = (
        edge.to_block_id if edge.from_block_id == self.block_id else edge.from_block_id
      )
      links.append((edge, other, value))

    blocks = await BlockService.get_many_indexed({other for _, other, _ in links})

    # Opening the email uses today's list preference. Stored bodies keep their identity.
    lists = [
      SolvedBlock(
        block=block,
        solved_content=CanonicalMailingList.model_validate_json(block.content),
      )
      for edge, other, _ in links
      if edge.to_block_id == self.block_id
      and edge.content == "publishes"
      and (block := blocks.get(other)) is not None
      and block.resolver == MAILING_LIST_RESOLVER
    ]
    as_newsletter = all(item.solved_content.as_newsletter for item in lists)
    bodies: list[_Body] = []
    details: list[_Link] = []
    for edge, other, value in links:
      block = blocks.get(other)
      if block is None:
        continue
      if edge.from_block_id == self.block_id and value.get("role") == "body":
        if block.resolver in TEXT_BODY_RESOLVERS | HTML_BODY_RESOLVERS:
          newsletter = (
            as_newsletter
            if lists
            else block.resolver in {NEWSLETTER_HTML_RESOLVER, NEWSLETTER_TEXT_RESOLVER}
          )
          bodies.append(_Body(block, ComponentRelation.model_validate(value), newsletter))
      elif not bodies_only and edge.content != "publishes":
        details.append(_Link(edge, block, value))
    return bodies, lists, details

  async def read_references(self) -> list[MaterialReference]:
    """Read direct references from the archived publication bodies, without using IMAP."""
    from .recommendations import discover_references

    bodies, _, _ = await self._parts(refresh=False, bodies_only=True)

    # Discovery is offline. Mail stores the original body inline.
    def original(formats: set[str]) -> str:
      return "\n".join(
        body.block.content
        for body in bodies
        if body.newsletter and body.block.storage is None and body.block.resolver in formats
      )

    items = await asyncio.to_thread(
      discover_references,
      html=original(HTML_BODY_RESOLVERS),
      text=original(TEXT_BODY_RESOLVERS),
    )
    return [
      MaterialReference(
        url=item.url,
        title=item.title,
        role=item.role,
        kind=item.kind,
        context={k: v for k, v in (("section", item.section), ("note", item.note)) if v},
      )
      for item in items
    ]

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = False,
  ) -> SolvedEmail:
    del materialize_missing
    root = CanonicalEmail.model_validate_json(await self.get_raw_content(refresh=refresh))
    parts, mailing_lists, details = await self._parts(refresh=refresh)
    bodies = [
      SolvedBody(
        block=part.block,
        relation=part.relation,
        solved_content=await part.reader().get_solved_content(
          refresh=refresh, materialize_missing=False
        ),
      )
      for part in parts
    ]
    mime_parts: list[SolvedBlock] = []
    participants: list[dict[str, typing.Any]] = []
    mailboxes: list[dict[str, typing.Any]] = []
    flags: list[dict[str, typing.Any]] = []
    parents: list[SolvedBlock] = []
    references: list[SolvedBlock] = []
    # Partial replays preserve existing rows. Insertion order is not header order.
    for edge, block, value in sorted(details, key=_header_order):
      if edge.from_block_id == self.block_id:
        role = value.get("role")
        if role in ("attachment", "inline") and block.resolver == MIME_PART_RESOLVER:
          header = CanonicalMimePart.model_validate_json(
            await block.get_hydrated_content(refresh=refresh)
          )
          mime_parts.append(
            SolvedBlock(block=block, solved_content=MimeHeader(root=header))
          )
        elif role in PARTICIPANT_ROLES and block.resolver == EMAIL_ADDRESS_RESOLVER:
          participants.append(
            {"relation": value, "address": await _solve_block(block, refresh=refresh)}
          )
        elif block.resolver == EMAIL_RESOLVER and edge.content.startswith(
          ("parent:", "reference:")
        ):
          links = parents if edge.content.startswith("parent:") else references
          links.append(_email_reference(block))
      elif value.get("type") == "contains" and block.resolver == MAILBOX_RESOLVER:
        mailboxes.append(
          {"relation": value, "mailbox": await _solve_block(block, refresh=refresh)}
        )
      elif edge.content == "tags" and block.resolver == MAIL_FLAG_RESOLVER:
        flags.append({"flag": await _solve_block(block, refresh=refresh)})
    return SolvedEmail(
      root=root,
      bodies=tuple(bodies),
      mailing_lists=tuple(mailing_lists),
      mime_parts=tuple(mime_parts),
      participants=tuple(participants),
      mailboxes=tuple(mailboxes),
      flags=tuple(flags),
      parents=tuple(parents),
      references=tuple(references),
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = False,
  ) -> str:
    root = CanonicalEmail.model_validate_json(await self.get_raw_content(refresh=refresh))
    if context == "lexical":
      return root.subject or root.message_id or "email"

    bodies, _, _ = await self._parts(refresh=refresh, bodies_only=True)
    texts = [root.subject]
    for body in reading_bodies(bodies):
      texts.append(await body.reader().get_text(refresh=refresh, materialize_missing=False))
    return "\n\n".join(item for item in texts if item) or root.message_id or "email"

  async def get_label(self, *, refresh: bool = False) -> str:
    root = CanonicalEmail.model_validate_json(await self.get_raw_content(refresh=refresh))
    return format_label("email", root.subject or root.message_id)


class _MailMetadata[Record: BaseModel](DocumentResolver[Record, str], rso_type=None):
  # Keep these projections local to the reader and indexer.
  local_methods = Resolver.local_methods | {"get_text", "get_label"}


class MailboxResolver(_MailMetadata[CanonicalMailbox], rso_type=MAILBOX_RESOLVER):
  def text_from(self, mailbox: CanonicalMailbox) -> str:
    roles = ", ".join(mailbox.special_uses)
    return mailbox.name if not roles else f"{mailbox.name}\nSpecial uses: {roles}"

  def label_from(self, mailbox: CanonicalMailbox) -> str:
    return format_label("mailbox", mailbox.name)


class EmailAddressResolver(
  _MailMetadata[CanonicalEmailAddress], rso_type=EMAIL_ADDRESS_RESOLVER
):
  def text_from(self, address: CanonicalEmailAddress) -> str:
    return address.address

  def label_from(self, address: CanonicalEmailAddress) -> str:
    return format_label("email address", address.address)


class MailFlagResolver(_MailMetadata[CanonicalMailFlag], rso_type=MAIL_FLAG_RESOLVER):
  def text_from(self, flag: CanonicalMailFlag) -> str:
    return flag.name if flag.description is None else f"{flag.name}: {flag.description}"

  def label_from(self, flag: CanonicalMailFlag) -> str:
    return format_label("mail flag", flag.name)


def resolve_mime_content(root: CanonicalMimePart, content: bytes) -> tuple[str, bytes]:
  """Choose the same content Resolver for materialized live and archive MIME."""
  resolver_id = (
    ResolverManager.match_media_type(root.media_type)
    or ResolverManager.match_media_type(detect_media_type(content))
    or "core.file.v1"
  )
  if resolver_id in {TEXT_RESOLVER, HTML_RESOLVER}:
    content = decode_part(content, root.charset).encode("utf-8")
  return resolver_id, content


class MailMimePartResolver(
  Resolver[SolvedMimePart, str],
  rso_type=MIME_PART_RESOLVER,
):
  async def materialize_content(self) -> BlockModel | None:
    with execution_scope(type(self)) as active:
      _, child = await self._read_part(materialize_missing=active)
      return child

  async def _read_part(
    self, *, materialize_missing: bool, refresh: bool = False
  ) -> tuple[CanonicalMimePart, BlockModel | None]:
    root = CanonicalMimePart.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )
    child = await get_related_block(self.block_id, content="content")
    if child is None and materialize_missing:
      child = await self._materialize(root)
    return root, child

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = False
  ) -> SolvedMimePart:
    root, child = await self._read_part(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return SolvedMimePart(
      root=root,
      content=LinkedBlock(block=child) if child is not None else None,
    )

  async def _materialize(self, root: CanonicalMimePart) -> BlockModel:
    source, mailbox, uid, part_id = await self._resolve_remote_context()
    setup = MailSourceConfig.model_validate(source.config)
    state = MailSourceState.model_validate(source.state or {})
    adapter = create_mail_adapter(setup.protocol, setup.parameters)
    if state.binding != adapter.binding:
      raise MailMaterializationUnavailable("Mail Source access binding is unavailable")
    try:
      async with adapter:
        raw = await adapter.fetch_part(mailbox, uid, part_id)
    except MailAdapterError as error:
      raise MailMaterializationUnavailable(str(error)) from error
    content = decode_transfer(raw, root.transfer_encoding)
    resolver_id, content = resolve_mime_content(root, content)

    source_id = source.id
    async with source_uow() as uow:
      existing = await uow.graph.blocks.get_related(self.block_id, content="content")
      if existing is not None:
        return existing
      if source_id is None:
        raise MailMaterializationUnavailable("Mail Source has no identity")
      live_source = await uow.sources.get(source_id)
      if live_source is None:
        raise MailMaterializationUnavailable("Mail Source no longer exists")
      storage = await resolve_writable_storage_async(live_source, uow)

    async with storage.prepare_write(content) as write_pointer, source_uow() as uow:
      metadata = await uow.graph.blocks.get(self.block_id, lock=True)
      if metadata is None:
        raise MailMaterializationUnavailable("MIME part no longer exists")
      existing = await uow.graph.blocks.get_related(self.block_id, content="content")
      if existing is not None:
        return existing
      if await uow.sources.get(source_id) is None:
        raise MailMaterializationUnavailable("Mail Source no longer exists")
      pointer = await write_pointer(uow.graph.storage)
      child = await uow.graph.blocks.create(
        BlockForm(
          storage=storage.storage_id,
          resolver=resolver_id,
          content=pointer,
        ),
      )

      await uow.graph.relations.create(
        row_id(metadata),
        row_id(child),
        "content",
      )
      return child

  async def _resolve_remote_context(self) -> tuple[SourceModel, MailboxFact, int, str]:
    async with source_uow(repeatable_read=True) as uow:
      incoming = uow.graph.relations.incoming_links
      owners: list[tuple[int, str]] = []
      for content, email in await incoming(self.block_id, resolver=EMAIL_RESOLVER):
        match _json(content):
          case {"role": "attachment" | "inline", "part_id": str(part_id)}:
            owners.append((row_id(email), part_id))
      if len(owners) != 1:
        raise MailMaterializationUnavailable("MIME part has no unique owning Email")
      email_id, part_id = owners[0]
      for content, mailbox in await incoming(email_id, resolver=MAILBOX_RESOLVER):
        match _json(content):
          case {"type": "contains", "uid": int(uid), "uid_validity": int(epoch)} if (
            type(uid) is int and type(epoch) is int and uid > 0 and epoch > 0
          ):
            sources = await uow.sources.linked_sources(row_id(mailbox), content="manages")
            for source in sources:
              if source.type == "extensions.mail.source.Source":
                fact = MailboxFact(
                  mailbox=CanonicalMailbox.model_validate_json(mailbox.content),
                  uid_validity=epoch,
                )
                return source, fact, uid, part_id
    raise MailMaterializationUnavailable("No live exact Mail occurrence is available")

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = False,
  ) -> str:
    del context, materialize_missing
    root = CanonicalMimePart.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )
    return "\n".join(
      item
      for item in (
        root.filename,
        root.description,
        root.media_type,
      )
      if item
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    root = CanonicalMimePart.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )
    return format_label(
      "mail MIME part", root.filename or root.description or root.media_type
    )
