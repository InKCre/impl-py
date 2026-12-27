from __future__ import annotations

import asyncio
from contextlib import suppress
import typing

import pydantic

from inkcre_core.business.source import (
  SearchableSource,
  SourceBase,
  SourceSearchError,
  SourceSearchPage,
  SourceTextSearchInput,
)
from inkcre_core.business.source.main import SourceNotFoundError
from app.persistence.source.uow import SourceUnitOfWork, source_uow
from app.schemas.job import JobModel
from app.schemas.source import SourceModel
from libs.obsrv.main import get_logger

from . import Extension
from .adapter import IMAPAdapter, access_binding, create_mail_adapter
from .live_search import MAIL_SEARCH_TIMEOUT, search_session
from .reconcile import MailGraphReconciler
from .schema import (
  FlagChangeFact,
  IMAPCheckpoint,
  MailAccessBinding,
  MailboxFact,
  MessageFact,
  MailBackfillConfig,
  MailCollectConfig,
  MailboxExclusionPolicy,
  MailSourceConfig,
  MailSourceState,
)


LOGGER = get_logger().getChild(__name__)


class MailSourceBindingError(RuntimeError):
  """A configured Source no longer points at its accepted access context."""


def _access(
  source: SourceModel, opened: MailAccessBinding | None = None
) -> tuple[MailSourceConfig, MailSourceState]:
  config = MailSourceConfig.model_validate(source.config)
  state = MailSourceState.model_validate(source.state or {})
  current = access_binding(config.parameters)
  if state.binding not in (None, current) or opened not in (None, current):
    raise MailSourceBindingError(
      "Mail Source access binding changed; create a new Source for a different context"
    )
  return config, state


class _Expunge(typing.NamedTuple):
  uid_validity: int
  uid: int


class MailSearchInput(SourceTextSearchInput):
  query: typing.Annotated[
    str,
    pydantic.StringConstraints(
      strip_whitespace=True, min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
  ]
  mailbox: str = pydantic.Field(default="INBOX", min_length=1, max_length=512)


async def _mail_extension_default_exclusions() -> MailboxExclusionPolicy:
  from app.business.extension import EXTENSION_HOST

  running = EXTENSION_HOST.running.get("inkcre/mail")
  if running is not None:
    extension_class = typing.cast(type[Extension], running.extension_class)
    return extension_class.config.default_excluded_mailboxes
  persisted = await EXTENSION_HOST.store.get("inkcre/mail")
  config = Extension.validate_config({} if persisted is None else persisted.config)
  return config.default_excluded_mailboxes


class Source(
  SourceBase[MailSourceConfig, MailCollectConfig, MailBackfillConfig],
  SearchableSource[MailSearchInput],
):
  """Collect Mail through one configured public protocol access context."""

  async def search(
    self, source: SourceModel, arguments: MailSearchInput
  ) -> SourceSearchPage:
    try:
      async with asyncio.timeout(MAIL_SEARCH_TIMEOUT):
        setup, _ = _access(source)
        exclusions = setup.excluded_mailboxes
        if exclusions is None:
          exclusions = await _mail_extension_default_exclusions()
        adapter = create_mail_adapter(setup.protocol, setup.parameters)
        with search_session(
          Extension.search_sessions, self._id, setup.parameters
        ) as session:
          return await adapter.search_mailbox(
            session, arguments.mailbox, arguments.query, arguments.limit, exclusions
          )
    except MailSourceBindingError:
      raise SourceSearchError("unavailable", "Mail Source access binding changed") from None
    except TimeoutError as error:
      LOGGER.warning("Mail search failed: %s (timeout)", type(error).__qualname__)
      raise SourceSearchError(
        "timeout", "Mail search timed out. Retry or check Source and IMAP latency."
      ) from None

  async def collect(self, job: JobModel, config: MailCollectConfig) -> None:
    await self._sync(job, None)

  async def backfill(self, job: JobModel, config: MailBackfillConfig) -> None:
    await self._sync(job, config)

  async def _sync(self, job: JobModel, interval: MailBackfillConfig | None) -> None:
    source, setup = await self._load_effective_source()
    diagnostics: list[dict[str, typing.Any]] = []
    counts = {"messages": 0, "flag_changes": 0, "removals": 0, "mailboxes": 0}
    if interval is None:
      job.state = {"diagnostics": diagnostics, "counts": counts}
      mark_seen = setup.ordinary_mark_as_seen
      action = "collection"
    else:
      job.state = {"diagnostics": diagnostics, "messages": 0}
      mark_seen = setup.backfill_mark_as_seen
      action = "backfill"
    adapter = create_mail_adapter(setup.protocol, setup.parameters)
    async with adapter:
      state = await self._bind(adapter.binding)
      exclusions = setup.excluded_mailboxes
      if exclusions is None:  # pragma: no cover - materialization postcondition
        raise RuntimeError("Mail Source exclusions were not materialized")
      for fact in await adapter.discover_mailboxes(exclusions):
        name = fact.mailbox.name
        try:
          mailbox_id = await self._ensure_mailbox(source, fact, state)
          checkpoint = state.checkpoints.get(str(mailbox_id))
          if interval is None:
            changes = await adapter.read_ordinary_changes(
              fact, checkpoint, source.created_at
            )
            messages = changes.messages
          else:
            changes = None
            messages = await adapter.read_backfill(fact, interval)
          for message in messages:
            await self._apply(source, mailbox_id, message, organize=interval is None)
            counts["messages"] += 1
            if mark_seen:
              seen = await self._mark_seen(adapter, name, message, diagnostics)
              if seen is not None:
                await self._apply(source, mailbox_id, seen)
          if changes is None:
            continue
          for change in changes.flag_changes:
            if await self._apply(source, mailbox_id, change):
              counts["flag_changes"] += 1
          if setup.synchronize_deletions:
            for uid in changes.removed_uids:
              removed = _Expunge(changes.next_checkpoint.uid_validity, uid)
              if await self._apply(source, mailbox_id, removed):
                counts["removals"] += 1
          await self._merge_checkpoint(mailbox_id, checkpoint, changes.next_checkpoint)
          state.checkpoints[str(mailbox_id)] = changes.next_checkpoint
          counts["mailboxes"] += 1
        except Exception as error:
          with suppress(Exception):
            LOGGER.exception(
              f"Mail mailbox {action} failed",
              extra={"source": self._id, "mailbox": name},
            )
          diagnostics.append({"scope": "mailbox", "mailbox": name, "message": str(error)})
    if interval is not None:
      job.state["messages"] = counts["messages"]

  async def _require_source(self, uow: SourceUnitOfWork, *, lock: bool) -> SourceModel:
    source = await uow.sources.get(self._id, lock=lock)
    if source is None:
      raise MailSourceBindingError("Mail Source no longer exists")
    return source

  async def _load_effective_source(self) -> tuple[SourceModel, MailSourceConfig]:
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=False)
      config, _ = _access(source)
    if config.excluded_mailboxes is not None:
      return source, config
    defaults = await _mail_extension_default_exclusions()
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=True)
      config, _ = _access(source)
      if config.excluded_mailboxes is None:
        config = config.model_copy(update={"excluded_mailboxes": defaults})
        source.config = config.model_dump(mode="json")
        await uow.sources.save(source)
      return source, config

  async def _bind(self, binding: MailAccessBinding) -> MailSourceState:
    # A checkpoint may have advanced while opening the IMAP connection.
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=True)
      _, state = _access(source, binding)
      if state.binding is None:
        state.binding = binding
        source.state = state.model_dump(mode="json")
        await uow.sources.save(source)
      return state

  @staticmethod
  async def _ensure_mailbox(
    source: SourceModel, fact: MailboxFact, state: MailSourceState
  ) -> int:
    async with source_uow() as uow:
      try:
        reconciler = await MailGraphReconciler.for_source(uow, source)
      except SourceNotFoundError as error:
        raise ValueError("Mail Source no longer exists") from error
      mailbox = await reconciler.ensure_mailbox(fact)
      if mailbox.id is None:
        raise RuntimeError("Persisted Mailbox has no ID")
      previous = state.checkpoints.get(str(mailbox.id))
      if previous is not None and previous.uid_validity != fact.uid_validity:
        await reconciler.clear_stale_epoch(mailbox.id, fact.uid_validity)
      return mailbox.id

  @staticmethod
  async def _mark_seen(
    adapter: IMAPAdapter,
    name: str,
    message: MessageFact,
    diagnostics: list[dict[str, typing.Any]],
  ) -> FlagChangeFact | None:
    if any(flag.casefold() == "\\seen" for flag in message.flags):
      return None
    try:
      await adapter.mark_seen(name, message.uid)
    except Exception as error:
      diagnostics.append(
        {"scope": "seen", "mailbox": name, "uid": message.uid, "message": str(error)}
      )
      return None
    return FlagChangeFact(
      uid_validity=message.uid_validity, uid=message.uid, flags=(*message.flags, "\\Seen")
    )

  @staticmethod
  async def _apply(
    source: SourceModel,
    mailbox_id: int,
    change: MessageFact | FlagChangeFact | _Expunge,
    *,
    organize: bool = False,
  ) -> bool:
    async with source_uow() as uow:
      mailbox = await uow.graph.blocks.get(mailbox_id)
      # The host locks and reloads the source by ID, including on older SDKs.
      try:
        reconciler = (
          await MailGraphReconciler.for_source(uow, source) if mailbox is not None else None
        )
      except SourceNotFoundError:
        reconciler = None
      if reconciler is None or mailbox is None:
        if isinstance(change, MessageFact):
          raise ValueError("Mail graph provenance is no longer available")
        return False
      match change:
        case MessageFact():
          await reconciler.reconcile_message(mailbox, change, organize=organize)
          return True
        case FlagChangeFact():
          return await reconciler.reconcile_flag_change(
            mailbox, change.uid_validity, change.uid, change.flags
          )
        case _Expunge():
          return await reconciler.remove_occurrence(
            mailbox, change.uid_validity, change.uid
          )

  async def _merge_checkpoint(
    self,
    mailbox_id: int,
    observed: IMAPCheckpoint | None,
    proposed: IMAPCheckpoint,
  ) -> None:
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=True)
      state = MailSourceState.model_validate(source.state or {})
      current = state.checkpoints.get(str(mailbox_id))
      if current != observed:
        return
      state.checkpoints[str(mailbox_id)] = proposed
      source.state = state.model_dump(mode="json")
      await uow.sources.save(source)
