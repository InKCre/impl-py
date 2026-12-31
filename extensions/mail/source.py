from __future__ import annotations

import asyncio
from contextlib import contextmanager
from functools import partial
import typing

from inkcre_core.business.source import (
  SearchableSource,
  SourceBase,
  SourceSearchError,
  SourceSearchPage,
)
from app.persistence.source.uow import SourceUnitOfWork, source_uow
from app.schemas.job import JobModel
from app.schemas.info_base import row_id
from app.schemas.source import SourceModel
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from . import Extension
from .adapter import access_binding, create_mail_adapter
from .live_search import MAIL_SEARCH_TIMEOUT, MailSearchInput, search_mailbox
from .reconcile import MailGraphReconciler, associate_collected_hits
from .schema import (
  FlagChangeFact,
  MailAccessBinding,
  MailboxFact,
  MailboxChanges,
  MessageFact,
  MailBackfillConfig,
  MailCollectConfig,
  MailboxExclusionPolicy,
  MailSourceConfig,
  MailSourceState,
)


LOGGER = DiagnosticLogger(f"inkcre.{__name__}")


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


async def _mail_extension_default_exclusions() -> MailboxExclusionPolicy:
  from app.business.extension import EXTENSION_HOST

  running = EXTENSION_HOST.running.get("inkcre/mail")
  if running is not None:
    extension_class = typing.cast(type[Extension], running.extension_class)
    return extension_class.config.default_excluded_mailboxes
  persisted = await EXTENSION_HOST.store.get("inkcre/mail")
  config = Extension.validate_config({} if persisted is None else persisted.config)
  return config.default_excluded_mailboxes


@contextmanager
def _attempt(
  diagnostics: list[dict[str, object]],
  source: int,
  action: str,
  name: str,
  uid: int | None = None,
) -> typing.Generator[None]:
  """A failed mailbox does not block the next. Marking seen never blocks progress."""
  try:
    yield
  except Exception as error:
    scope: dict[str, object]
    if uid is None:
      LOGGER.exception(
        f"Mail mailbox {action} failed", extra={"source": source, "mailbox": name}
      )
      scope = {"scope": "mailbox"}
    else:
      scope = {"scope": "seen", "uid": uid}
    diagnostics.append({**scope, "mailbox": name, "message": str(error)})


class Source(
  SourceBase[MailSourceConfig, MailCollectConfig, MailBackfillConfig],
  SearchableSource[MailSearchInput],
):
  """Collect Mail through one configured public protocol access context."""

  async def search(
    self, source: SourceModel, arguments: MailSearchInput
  ) -> SourceSearchPage:
    try:
      async with asyncio.timeout(MAIL_SEARCH_TIMEOUT) as timeout:
        setup, _ = _access(source)
        exclusions = setup.excluded_mailboxes or await _mail_extension_default_exclusions()
        page = await search_mailbox(
          Extension.search_sessions,
          self._id,
          setup.parameters,
          arguments,
          exclusions,
          deadline=timeout.when(),
        )
    except MailSourceBindingError:
      raise SourceSearchError("unavailable", "Mail Source access binding changed") from None
    except TimeoutError as error:
      LOGGER.warning("Mail search failed: %s (timeout)", type(error).__qualname__)
      raise SourceSearchError(
        "timeout", "Mail search timed out. Retry or check Source and IMAP latency."
      ) from None
    if source.block is not None and page.hits:
      async with source_uow() as uow:
        page = await associate_collected_hits(
          uow, source.block, page, query=arguments.query
        )
    return page

  async def collect(self, job: JobModel, config: MailCollectConfig) -> None:
    await self._sync(job, None)

  async def backfill(self, job: JobModel, config: MailBackfillConfig) -> None:
    await self._sync(job, config)

  async def _sync(self, job: JobModel, interval: MailBackfillConfig | None) -> None:
    source, setup, exclusions = await self._load_effective_source()
    diagnostics: list[dict[str, object]] = []
    counts = {"messages": 0, "flag_changes": 0, "removals": 0, "mailboxes": 0}
    if interval is None:
      job.state = {"diagnostics": diagnostics, "counts": counts}
      mark_seen = setup.ordinary_mark_as_seen
      action = "collection"
    else:
      job.state = {"diagnostics": diagnostics, "messages": 0}
      mark_seen = setup.backfill_mark_as_seen
      action = "backfill"

    attempt = partial(_attempt, diagnostics, self._id, action)
    adapter = create_mail_adapter(setup.protocol, setup.parameters)
    async with adapter:
      state = await self._bind(adapter.binding)
      for fact in await adapter.discover_mailboxes(exclusions):
        name = fact.mailbox.name
        with attempt(name):
          mailbox_id = await self._ensure_mailbox(fact, state)
          checkpoint = state.checkpoints.get(str(mailbox_id))
          if interval is None:
            changes = await adapter.read_ordinary_changes(
              fact,
              checkpoint,
              source.created_at,
              synchronize_deletions=setup.synchronize_deletions,
            )
            messages = changes.messages
          else:
            changes = None
            messages = await adapter.read_backfill(fact, interval)
          if checkpoint and checkpoint.uid_validity != fact.uid_validity:
            # SELECT has now verified the UID namespace observed during discovery.
            async with source_uow() as uow:
              locked, _, _ = await self._current(uow, state, mailbox_id)
              graph = await MailGraphReconciler.for_source(uow, locked)
              await graph.clear_stale_epoch(mailbox_id, fact.uid_validity)
          for message in messages:
            await self._apply(state, mailbox_id, message, organize=interval is None)
            counts["messages"] += 1
            if mark_seen and not any(flag.casefold() == "\\seen" for flag in message.flags):
              with attempt(name, message.uid):
                await adapter.mark_seen(fact, message.uid)
                seen = FlagChangeFact(
                  uid_validity=message.uid_validity,
                  uid=message.uid,
                  flags=(*message.flags, "\\Seen"),
                )
                await self._apply(state, mailbox_id, seen)
          if changes is None:
            continue
          if changes.removed_uid_ranges is None:
            diagnostics.append(
              {
                "scope": "removals",
                "mailbox": name,
                "message": "Cannot confirm removals without QRESYNC and HIGHESTMODSEQ",
              }
            )
          flagged, removed = await self._merge_checkpoint(state, mailbox_id, changes)
          counts["flag_changes"] += flagged
          counts["removals"] += removed
          state.checkpoints[str(mailbox_id)] = changes.next_checkpoint
          counts["mailboxes"] += 1
    if interval is not None:
      job.state["messages"] = counts["messages"]

  async def _require_source(self, uow: SourceUnitOfWork, *, lock: bool) -> SourceModel:
    source = await uow.sources.get(self._id, lock=lock)
    if source is None:
      raise MailSourceBindingError("Mail Source no longer exists")
    return source

  async def _load_effective_source(
    self,
  ) -> tuple[SourceModel, MailSourceConfig, MailboxExclusionPolicy]:
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=False)
      config, _ = _access(source)
    if config.excluded_mailboxes is not None:
      return source, config, config.excluded_mailboxes
    defaults = await _mail_extension_default_exclusions()
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=True)
      config, _ = _access(source)
      if config.excluded_mailboxes is None:
        config.excluded_mailboxes = defaults
        source.config = config.model_dump(mode="json")
        await uow.sources.save(source)
      return source, config, config.excluded_mailboxes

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

  async def _ensure_mailbox(self, fact: MailboxFact, base: MailSourceState) -> int:
    async with source_uow() as uow:
      source = await self._require_source(uow, lock=True)
      _access(source, base.binding)
      reconciler = await MailGraphReconciler.for_source(uow, source)
      return row_id(await reconciler.ensure_mailbox(fact))

  async def _current(
    self, uow: SourceUnitOfWork, base: MailSourceState, mailbox_id: int
  ) -> tuple[SourceModel, MailSourceConfig, MailSourceState]:
    """Reject stale observations under the same lock used to apply each graph write."""
    source = await self._require_source(uow, lock=True)
    setup, state = _access(source, base.binding)
    key = str(mailbox_id)
    if state.checkpoints.get(key) != base.checkpoints.get(key):
      raise MailSourceBindingError("Mailbox progress changed during collection")
    return source, setup, state

  async def _apply(
    self,
    base: MailSourceState,
    mailbox_id: int,
    change: MessageFact | FlagChangeFact,
    *,
    organize: bool = False,
  ) -> bool:
    async with source_uow() as uow:
      source, _, _ = await self._current(uow, base, mailbox_id)
      mailbox = await uow.graph.blocks.get(mailbox_id)
      if mailbox is None:
        raise MailSourceBindingError("Mail graph provenance is no longer available")
      reconciler = await MailGraphReconciler.for_source(uow, source)
      if isinstance(change, MessageFact):
        await reconciler.reconcile_message(mailbox, change, organize=organize)
        return True
      return await reconciler.reconcile_flag_change(
        mailbox, change.uid_validity, change.uid, change.flags
      )

  async def _merge_checkpoint(
    self, base: MailSourceState, mailbox_id: int, changes: MailboxChanges
  ) -> tuple[int, int]:
    async with source_uow() as uow:
      source, setup, state = await self._current(uow, base, mailbox_id)
      counts = (0, 0)
      proposed = changes.next_checkpoint
      removed = (changes.removed_uid_ranges or ()) if setup.synchronize_deletions else ()
      if changes.flag_changes or removed:
        reconciler = await MailGraphReconciler.for_source(uow, source)
        counts = await reconciler.reconcile_delta(
          mailbox_id,
          proposed.uid_validity,
          {change.uid: change.flags for change in changes.flag_changes},
          removed,
        )
      if proposed != state.checkpoints.get(str(mailbox_id)):
        state.checkpoints[str(mailbox_id)] = proposed
        source.state = state.model_dump(mode="json")
        await uow.sources.save(source)
      return counts
