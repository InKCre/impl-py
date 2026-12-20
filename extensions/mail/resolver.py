from __future__ import annotations

import asyncio
import typing

from bs4 import BeautifulSoup

from inkcre_core.context import execution_scope
from app.business.info_base.services import BlockService
from app.business.info_base.commands import get_related_block
from app.business.info_base.resolver import (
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
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel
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
  _persisted_id,
)
from .schema import (
  CanonicalEmail,
  CanonicalEmailAddress,
  CanonicalMailbox,
  CanonicalMailFlag,
  CanonicalMailingList,
  CanonicalMimePart,
  MailSourceConfig,
  MailSourceState,
  PARTICIPANT_ROLES,
  SolvedBlock,
  SolvedBody,
  SolvedEmail,
  SolvedMailingList,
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


class _MailThread:
  """Share loaded blocks and completed replies within one top-level read."""

  def __init__(self) -> None:
    self.blocks: dict[int, BlockModel] = {}
    self.solved: dict[int, SolvedEmail | None] = {}


async def _solve_block(
  block: BlockModel, *, refresh: bool = False, thread: _MailThread | None = None
) -> SolvedBlock:
  resolver = ResolverManager.get(block)
  if thread is not None and type(resolver) is EmailResolver:
    resolver._thread = thread
  solved = await resolver.get_solved_content(
    refresh=refresh,
    materialize_missing=False,
  )
  return SolvedBlock(block=block, solved_content=solved)


class _Body(typing.NamedTuple):
  block: BlockModel
  relation: ComponentRelation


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
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True) -> str:
    source = await super()._get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return await asyncio.to_thread(clean_newsletter_html, source)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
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

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True) -> str:
    source = await super()._get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return clean_newsletter_text(source)


class MailingListResolver(
  Resolver[CanonicalMailingList | SolvedMailingList, str], rso_type=MAILING_LIST_RESOLVER
):
  async def _root(self, refresh: bool = False) -> CanonicalMailingList:
    return CanonicalMailingList.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    del materialize_missing
    root = await self._root(refresh)
    async with graph_uow() as uow:
      publications = await uow.blocks.find_json_field(
        MAILING_LIST_RESOLVER, "list_id", root.list_id
      )
      relations = await uow.relations.get_outgoing_many(
        tuple(_persisted_id(block) for block in publications)
      )
      ids = {relation.to_ for relation in relations if relation.content == "publishes"}
    emails = tuple(
      SolvedBlock(
        block=block, solved_content=CanonicalEmail.model_validate_json(block.content)
      )
      for block in await BlockService.get_many(ids)
      if block.resolver == EMAIL_RESOLVER
    )
    return SolvedMailingList(root=root, emails=emails)

  async def lexical_fields(self, *, materialize_missing: bool) -> tuple[str, str]:
    root = await self._root()
    return self._text(root), self._label(root)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    return self._text(await self._root(refresh))

  @staticmethod
  def _text(root: CanonicalMailingList) -> str:
    return "\n".join(
      value for value in (root.display_name, root.name, root.list_id) if value
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    return self._label(await self._root(refresh))

  @staticmethod
  def _label(root: CanonicalMailingList) -> str:
    return format_label("mailing list", root.display_name or root.name or root.list_id)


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
  # Only fresh child resolvers inherit the current read.
  _thread: _MailThread | None = None
  lexical_parts = {
    **{kind: ({"role": "body"}, 0) for kind in TEXT_BODY_RESOLVERS},
    **{kind: ({"role": "body"}, 1) for kind in HTML_BODY_RESOLVERS},
  }

  async def _parts(
    self, *, refresh: bool, thread: _MailThread | None = None
  ) -> tuple[list[_Body], list[_Link]]:
    # Only the full thread needs headers, attachments and incoming relations.
    edges = await self.get_relations(refresh=refresh, include_in=thread is not None)
    links: list[tuple[RelationModel, int, dict[str, object]]] = []
    for edge in edges:
      value = _json(edge.content) or {}
      if value.get("type") == "material reference":
        continue
      if thread is None and value.get("role") != "body":
        continue
      other = edge.to_ if edge.from_ == self.block_id else edge.from_
      links.append((edge, other, value))

    blocks = thread.blocks if thread is not None else {}
    if missing := {other for _, other, _ in links} - blocks.keys():
      for block in await BlockService.get_many(missing):
        blocks[_persisted_id(block)] = block

    bodies: list[_Body] = []
    details: list[_Link] = []
    for edge, other, value in links:
      block = blocks.get(other)
      if block is None:
        continue
      if edge.from_ == self.block_id and value.get("role") == "body":
        if block.resolver in TEXT_BODY_RESOLVERS | HTML_BODY_RESOLVERS:
          bodies.append(_Body(block, ComponentRelation.model_validate(value)))
      else:
        details.append(_Link(edge, block, value))
    return bodies, details

  async def read_references(self) -> list[MaterialReference]:
    """Read editorial links from the archived body alternatives, without using IMAP."""
    from .recommendations import discover_recommendations

    parts = [
      edge.to_
      for edge in await self.get_relations(include_in=False)
      if (_json(edge.content) or {}).get("role") == "body"
    ]
    bodies = await BlockService.get_many(parts)

    def body(resolver: str) -> str:
      return "\n".join(b.content for b in bodies if b.resolver == resolver)

    items = await asyncio.to_thread(
      discover_recommendations,
      html=body(NEWSLETTER_HTML_RESOLVER),
      text=body(NEWSLETTER_TEXT_RESOLVER),
    )
    return [
      MaterialReference(
        url=item.url,
        title=item.title,
        role="recommendation",
        context={k: v for k, v in (("section", item.section), ("note", item.note)) if v},
      )
      for item in items
    ]

  async def _root(self, refresh: bool = False) -> CanonicalEmail:
    return CanonicalEmail.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> SolvedEmail:
    del materialize_missing
    thread = self._thread or _MailThread()
    if self.block_id in thread.solved:
      previous = thread.solved[self.block_id]
      if previous is None:
        raise RecursionError(f"Circular Mail reference to block {self.block_id}")
      return previous
    thread.solved[self.block_id] = None
    thread.blocks[self.block_id] = self._block
    root = await self._root(refresh)
    parts, details = await self._parts(refresh=refresh, thread=thread)
    bodies = [
      SolvedBody(
        block=block,
        relation=relation,
        solved_content=await ResolverManager.get(block).get_solved_content(
          refresh=refresh, materialize_missing=False
        ),
      )
      for block, relation in parts
    ]
    mailing_lists: list[SolvedBlock] = []
    mime_parts: list[SolvedBlock] = []
    participants: list[dict[str, typing.Any]] = []
    mailboxes: list[dict[str, typing.Any]] = []
    flags: list[dict[str, typing.Any]] = []
    parents: list[SolvedBlock] = []
    references: list[SolvedBlock] = []
    # Partial replays preserve existing rows. Insertion order is not header order.
    for edge, block, value in sorted(details, key=_header_order):
      if edge.from_ == self.block_id:
        role = value.get("role")
        if role in ("attachment", "inline") and block.resolver == MIME_PART_RESOLVER:
          mime_parts.append(await _solve_block(block, refresh=refresh))
        elif role in PARTICIPANT_ROLES and block.resolver == EMAIL_ADDRESS_RESOLVER:
          participants.append(
            {"relation": value, "address": await _solve_block(block, refresh=refresh)}
          )
        elif block.resolver == EMAIL_RESOLVER and edge.content.startswith(
          ("parent:", "reference:")
        ):
          links = parents if edge.content.startswith("parent:") else references
          links.append(await _solve_block(block, refresh=refresh, thread=thread))
      elif edge.content == "publishes" and block.resolver == MAILING_LIST_RESOLVER:
        mailing_lists.append(
          SolvedBlock(
            block=block,
            solved_content=CanonicalMailingList.model_validate_json(block.content),
          )
        )
      elif value.get("type") == "contains" and block.resolver == MAILBOX_RESOLVER:
        mailboxes.append(
          {"relation": value, "mailbox": await _solve_block(block, refresh=refresh)}
        )
      elif edge.content == "tags" and block.resolver == MAIL_FLAG_RESOLVER:
        flags.append({"flag": await _solve_block(block, refresh=refresh)})
    solved = SolvedEmail(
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
    thread.solved[self.block_id] = solved
    return solved

  async def lexical_fields(self, *, materialize_missing: bool) -> tuple[str, str]:
    title = (await self._root()).title
    return title or "email", format_label("email", title)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    root = await self._root(refresh)
    if context == "lexical":
      return root.title or "email"

    bodies, _ = await self._parts(refresh=refresh)
    texts = [root.subject]
    for body in reading_bodies(bodies):
      texts.append(
        await ResolverManager.get(body.block).get_text(
          refresh=refresh, materialize_missing=False
        )
      )
    return "\n\n".join(item for item in texts if item) or root.message_id or "email"

  async def get_label(self, *, refresh: bool = False) -> str:
    return format_label("email", (await self._root(refresh)).title)


class MailboxResolver(
  Resolver[CanonicalMailbox, str],
  rso_type=MAILBOX_RESOLVER,
):
  def __post_init__(self, raw_content=None) -> None:
    if raw_content is not None:
      self.set_solved_content(CanonicalMailbox.model_validate_json(raw_content))

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    del materialize_missing
    return CanonicalMailbox.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ) -> str:
    del context, materialize_missing
    mailbox = await self.get_solved_content(refresh=refresh)
    roles = ", ".join(mailbox.special_uses)
    return mailbox.name if not roles else f"{mailbox.name}\nSpecial uses: {roles}"

  async def get_label(self, *, refresh=False) -> str:
    mailbox = await self.get_solved_content(refresh=refresh)
    return format_label("mailbox", mailbox.name)


class EmailAddressResolver(
  Resolver[CanonicalEmailAddress, str],
  rso_type=EMAIL_ADDRESS_RESOLVER,
):
  def __post_init__(self, raw_content=None) -> None:
    if raw_content is not None:
      self.set_solved_content(CanonicalEmailAddress.model_validate_json(raw_content))

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    del materialize_missing
    return CanonicalEmailAddress.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ) -> str:
    del context, materialize_missing
    return (await self.get_solved_content(refresh=refresh)).address

  async def get_label(self, *, refresh=False) -> str:
    address = await self.get_solved_content(refresh=refresh)
    return format_label("email address", address.address)


class MailFlagResolver(
  Resolver[CanonicalMailFlag, str],
  rso_type=MAIL_FLAG_RESOLVER,
):
  def __post_init__(self, raw_content=None) -> None:
    if raw_content is not None:
      self.set_solved_content(CanonicalMailFlag.model_validate_json(raw_content))

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    del materialize_missing
    return CanonicalMailFlag.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ) -> str:
    del context, materialize_missing
    flag = await self.get_solved_content(refresh=refresh)
    return flag.name if flag.description is None else f"{flag.name}: {flag.description}"

  async def get_label(self, *, refresh=False) -> str:
    flag = await self.get_solved_content(refresh=refresh)
    return format_label("mail flag", flag.name)


class MailMimePartResolver(
  Resolver[SolvedMimePart, str],
  rso_type=MIME_PART_RESOLVER,
):
  async def _root(self, refresh: bool = False) -> CanonicalMimePart:
    return CanonicalMimePart.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )

  async def materialize_content(self) -> BlockModel | None:
    with execution_scope(type(self)) as active:
      _, child = await self._read_part(materialize_missing=active)
      return child

  async def _read_part(
    self, *, materialize_missing: bool, refresh: bool = False
  ) -> tuple[CanonicalMimePart, BlockModel | None]:
    root = await self._root(refresh)
    child = await get_related_block(self.block_id, content="content")
    if child is None and materialize_missing:
      child = await self._materialize(root)
    return root, child

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> SolvedMimePart:
    root, child = await self._read_part(
      refresh=refresh, materialize_missing=materialize_missing
    )
    return SolvedMimePart(
      root=root,
      content=await _solve_block(child, refresh=refresh) if child is not None else None,
    )

  async def _materialize(self, root: CanonicalMimePart) -> BlockModel:
    context = await self._resolve_remote_context()
    source, mailbox_name, uid, part_id = context
    setup = MailSourceConfig.model_validate(source.config)
    state = MailSourceState.model_validate(source.state or {})
    adapter = create_mail_adapter(setup.protocol, setup.parameters)
    try:
      async with adapter:
        if state.binding is None or state.binding != adapter.binding:
          raise MailMaterializationUnavailable("Mail Source access binding is unavailable")
        raw = await adapter.fetch_part(mailbox_name, uid, part_id)
    except MailAdapterError as error:
      raise MailMaterializationUnavailable(str(error)) from error
    content = decode_transfer(raw, root.transfer_encoding)
    resolver_id = (
      ResolverManager.match_media_type(root.media_type)
      or ResolverManager.match_media_type(detect_media_type(content))
      or "core.file.v1"
    )
    if resolver_id in {TEXT_RESOLVER, HTML_RESOLVER}:
      content = decode_part(content, root.charset).encode("utf-8")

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
        _persisted_id(metadata),
        _persisted_id(child),
        "content",
      )
      return child

  async def _resolve_remote_context(self) -> tuple[SourceModel, str, int, str]:
    async with source_uow() as uow:
      owner_relations = await uow.graph.relations.get(self.block_id, include_out=False)
      owner_blocks = {
        b.id: b
        for b in await uow.graph.blocks.get_many(tuple(r.from_ for r in owner_relations))
      }
      owners: list[tuple[int, str]] = []
      for relation in owner_relations:
        value = _json(relation.content)
        owner = owner_blocks.get(relation.from_)
        if (
          value
          and value.get("role") in {"attachment", "inline"}
          and isinstance(value.get("part_id"), str)
          and owner is not None
          and owner.resolver == EMAIL_RESOLVER
        ):
          owners.append((_persisted_id(owner), value["part_id"]))
      if len(owners) != 1:
        raise MailMaterializationUnavailable("MIME part has no unique owning Email")
      email_id, part_id = owners[0]
      occurrences = await uow.graph.relations.get(email_id, include_out=False)
      mailboxes = {
        b.id: b
        for b in await uow.graph.blocks.get_many(tuple(r.from_ for r in occurrences))
      }
      for occurrence in occurrences:
        locator = _json(occurrence.content)
        mailbox = mailboxes.get(occurrence.from_)
        if (
          not locator
          or locator.get("type") != "contains"
          or not isinstance(locator.get("uid"), int)
          or mailbox is None
          or mailbox.resolver != MAILBOX_RESOLVER
        ):
          continue
        manages = await uow.graph.relations.get(
          _persisted_id(mailbox), include_out=False, content="manages"
        )
        for manages_relation in manages:
          source = await uow.sources.get_by_block(manages_relation.from_)
          if source is None or source.type != "extensions.mail.source.Source":
            continue
          mailbox_content = CanonicalMailbox.model_validate_json(mailbox.content)
          return source, mailbox_content.name, locator["uid"], part_id
    raise MailMaterializationUnavailable("No live exact Mail occurrence is available")

  async def lexical_fields(self, *, materialize_missing: bool) -> tuple[str, str]:
    root = await self._root()
    return self._text(root), self._label(root)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context, materialize_missing
    return self._text(await self._root(refresh))

  @staticmethod
  def _text(root: CanonicalMimePart) -> str:
    return "\n".join(
      item for item in (root.filename, root.description, root.media_type) if item
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    return self._label(await self._root(refresh))

  @staticmethod
  def _label(root: CanonicalMimePart) -> str:
    return format_label(
      "mail MIME part", root.filename or root.description or root.media_type
    )
