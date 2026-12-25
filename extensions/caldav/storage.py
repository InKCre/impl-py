from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import format_datetime
from functools import partial
from hashlib import sha256
import re
import threading
from typing import overload
from uuid import uuid4

import anyio
from radicale import item as dav_item
from radicale import storage
from radicale.item import filter as dav_filter

from .graph import DAVGraph, SYNC_PREFIX, dav_transaction
from .codec import CALENDAR_COMPONENTS, normalize, task_payload
from .read_cache import DAVText, DAVTextCache
from .schema import (
  CALENDAR,
  CONTACT,
  Collection,
  CollectionContent,
  NextcloudResource,
  Resource,
  ResourceContent,
)

move_etag: ContextVar[str | None] = ContextVar("caldav_move_etag", default=None)
attachment_storage_id: ContextVar[int | None] = ContextVar(
  "caldav_attachment_storage_id", default=None
)
writeback_collections: ContextVar[dict[str, str]] = ContextVar(
  "caldav_nextcloud_collections", default={}
)


@dataclass
class PutState:
  # References from the same transaction that Radicale used to check preconditions.
  submitted: bytearray = field(repr=False)
  previous: str | None = None
  stored: str | None = None
  conflict_public_key: str | None = None

  def matches_submission(self, text: str) -> bool:
    return text.encode() == self.submitted


put_state: ContextVar[PutState | None] = ContextVar("caldav_put_state", default=None)


def resource_key(path: str) -> str:
  return sha256(path.strip("/").encode()).hexdigest()[:24]


@dataclass
class SyncState:
  cache_hits: int = 0
  cache_misses: int = 0
  request_token_key: str | None = None
  rejection_reason: str | None = None
  returned_tokens: dict[str, str] = field(default_factory=dict)
  returned_tokens_limited: bool = False

  def record_token(self, path: str, token: str) -> None:
    path_key = resource_key(path)
    if path_key in self.returned_tokens:
      return
    if len(self.returned_tokens) == 32:
      self.returned_tokens_limited = True
      return
    self.returned_tokens[path_key] = _sync_token_key(token)


sync_state: ContextVar[SyncState | None] = ContextVar("caldav_sync_state", default=None)


def _sync_token_key(token: str) -> str:
  return sha256(token.encode()).hexdigest()[:24]


class DAVPreconditionError(RuntimeError):
  pass


class DAVReadItem(dav_item.Item):
  def __init__(
    self, collection: storage.BaseCollection, href: str, modified: str, body: DAVText
  ):
    super().__init__(
      collection=collection, href=href, text=body.text, last_modified=modified
    )
    self._body = body

  @property
  def component_name(self) -> str:
    name = self._body.component_name
    if name is None:
      # In a canonical resource all instances share one component type.
      # An exact line skips time zones, folded lines and escaped newlines.
      text = self._body.text
      if text.startswith("BEGIN:VCALENDAR\r\n"):
        component = re.search(r"\r\nBEGIN:(VEVENT|VTODO|VJOURNAL)\r\n", text)
        if component:
          name = component[1]
      if name is None:
        name = super().component_name
      if not name or name in CALENDAR_COMPONENTS:
        self._body.component_name = name
    return name


class DAVCollection(storage.BaseCollection):
  def __init__(self, store: "Storage", value: Collection):
    self.graph = store.graph
    self.exports = store.exports
    self.item_texts = store.item_texts
    self.value = value

  def serialize(self, vcf_to_ics: bool = False, ShareActions: dict | None = None) -> str:
    if vcf_to_ics or ShareActions or self.graph.writable or self.value.block_id is None:
      return super().serialize(vcf_to_ics, ShareActions or {})

    etag = self.etag
    cached = self.exports.get(etag)
    if cached is not None:
      return cached.text
    text = super().serialize()
    self.exports.remember(etag, DAVText(text))
    return text

  @property
  def path(self):
    return self.value.content.path

  @property
  def etag(self) -> str:
    if self.value.block_id is None:
      return super().etag
    fingerprint = anyio.from_thread.run(self.graph.collection_fingerprint, self.value)
    return f'"{fingerprint}"'

  @property
  def last_modified(self):
    modified = anyio.from_thread.run(self.graph.last_modified, self.value)
    return format_datetime(modified.astimezone(UTC), usegmt=True)

  @overload
  def get_meta(self, key: None = None) -> dict[str, str]: ...

  @overload
  def get_meta(self, key: str) -> str | None: ...

  def get_meta(self, key: str | None = None) -> dict[str, str] | str | None:
    props = self.value.content.props
    return dict(props) if key is None else props.get(key)

  def set_meta(self, props):
    self.graph.changed = True
    self.value.content.props = dict(props)
    self.value.modified = datetime.now(UTC)

  def _item(self, value: Resource):
    return dav_item.Item(
      collection=self,
      href=value.content.href,
      text=value.content.text,
      last_modified=format_datetime(value.modified.astimezone(UTC), usegmt=True),
    )

  def get_multi(self, hrefs):
    requested = tuple(dict.fromkeys(hrefs))
    missing = tuple(href for href in requested if href not in self.value.items)
    anyio.from_thread.run(self.graph.get_items, (self.value,), missing)
    for href in requested:
      value = self.value.items.get(href)
      yield href, self._item(value) if value else None

  def get_all(self):
    if not self.graph.writable and self.value.block_id is not None and self.tag:
      rows, hits = anyio.from_thread.run(
        self.graph.read_item_texts, self.value, self.item_texts
      )
      state = sync_state.get()
      if state is not None and hits is not None:
        state.cache_hits += hits
        state.cache_misses += len(rows) - hits
      for href, modified, body in rows:
        yield DAVReadItem(
          self, href, format_datetime(modified.astimezone(UTC), usegmt=True), body
        )
      return
    anyio.from_thread.run(self.graph.get_items, (self.value,), None)
    for href in sorted(self.value.items):
      yield self._item(self.value.items[href])

  def get_filtered(self, filters):
    filters = tuple(filters)
    if self.tag == "VCALENDAR":
      tag, start, end, simple = dav_filter.simplify_prefilters(filters, self.tag)
      if simple and start == dav_filter.TIMESTAMP_MIN and end == dav_filter.TIMESTAMP_MAX:
        for item in self.get_all():
          if tag is None or item.component_name == tag:
            yield item, True
        return
    yield from super().get_filtered(filters)

  def has_uid(self, uid):
    if self.graph.is_resource_put(self.value):
      return anyio.from_thread.run(self.graph.has_put_uid, self.value, uid)
    return super().has_uid(uid)

  def upload(self, href, item):
    item.prepare()
    single_put = self.graph.is_resource_put(self.value, href)
    if not single_put:
      anyio.from_thread.run(self.graph.get_items, (self.value,), None)
    old = self.value.items.get(href)
    task_put = single_put and item.component_name == "VTODO"
    state = put_state.get() if task_put else None
    # Legacy descriptions can still be stored as separate graph properties.
    linked = old and old.block_id is not None and self.graph.properties.get(old.block_id)
    text = normalize(
      item.serialize(), submitted_task=state.submitted if state and not linked else None
    )
    if old and task_put:
      payload = task_payload(text)
      if payload is not None and payload == task_payload(old.content.text):
        # Radicale has checked If-Match under this transaction's write lock.
        # A transformed PUT cannot return a validator. Even when the task
        # is unchanged, the writer needs its href and ETag on the next sync.
        if state is not None and not state.matches_submission(old.content.text):
          anyio.from_thread.run(self.graph.republish_task, old)
        previous = self._item(old)
        return previous, previous
    resource = Resource(
      ResourceContent(href=href, text=text),
      CONTACT if self.tag == "VADDRESSBOOK" else CALENDAR,
      block_id=old.block_id if old else None,
      nextcloud=old.nextcloud if old else None,
      resync=old.resync if old else 0,
    )
    target = writeback_collections.get().get(self.path)
    if self.tag == "VCALENDAR" and target and (not old or old.content != resource.content):
      if old is None:
        resource.nextcloud = NextcloudResource(
          collection_path=self.path, collection_url=target, href=href
        )
      binding = resource.nextcloud
      if (
        binding
        and binding.collection_path == self.path
        and binding.collection_url == target
      ):
        self.graph.writeback.append((self.value, resource))
    self.graph.changed = True
    self.value.items[href] = resource
    if single_put:
      self.graph.put_resource = self.value, resource
    self.value.modified = datetime.now(UTC)
    return self._item(self.value.items[href]), self._item(old) if old else None

  def delete(self, href=None):
    if href is not None:
      anyio.from_thread.run(self.graph.get_items, (self.value,), None)
      if href not in self.value.items:
        raise storage.ComponentNotFoundError(href)
      self.graph.changed = True
      del self.value.items[href]
      self.value.modified = datetime.now(UTC)
      return
    self.graph.changed = True
    for path in tuple(self.graph.collections):
      if path == self.path or path.startswith(self.path + "/"):
        del self.graph.collections[path]

  def sync(self, old_token: str | None = None) -> tuple[str, Iterable[str]]:
    revision = self.etag.strip('"')
    previous = old_token
    state = sync_state.get()
    if old_token:
      if not old_token.startswith(SYNC_PREFIX):
        if state is not None:
          state.rejection_reason = "unrecognized-prefix"
        raise ValueError("Invalid DAV sync token")
      previous = old_token[len(SYNC_PREFIX) :]
      if re.fullmatch("[0-9a-f]{64}", previous) is None:
        if state is not None:
          state.rejection_reason = "invalid-format"
        raise ValueError("Invalid DAV sync token")
      if state is not None:
        state.request_token_key = _sync_token_key(old_token)
    # Radicale omits the argument for PROPFIND and passes "" for initial REPORT.
    try:
      changed = anyio.from_thread.run(
        self.graph.sync_publication, self.value, revision, previous
      )
    except ValueError:
      if state is not None and previous:
        state.rejection_reason = "revision-rejected"
      raise
    token = SYNC_PREFIX + revision
    if state is not None:
      state.record_token(self.path, token)
    return token, changed


class Storage(storage.BaseStorage):
  _is_collision_free = True
  _supports_unicode = True

  def __init__(self, configuration):
    super().__init__(configuration)
    self._local = threading.local()
    self.exports = DAVTextCache(max_bytes=8 * 1024 * 1024, max_entries=128)
    self.item_texts = DAVTextCache(max_bytes=16 * 1024 * 1024, max_entries=8192)

  @property
  def graph(self) -> DAVGraph:
    return self._local.graph

  @contextmanager
  def acquire_lock(self, mode, user="", *args, **kwargs):
    if mode not in ("r", "w"):
      raise ValueError("Invalid DAV storage lock mode")
    if mode == "r" and getattr(self._local, "graph", None) is not None:
      yield
      return
    transaction = dav_transaction(
      mode,
      writeback_enabled=mode == "w" and bool(writeback_collections.get()),
      attachment_storage_id=attachment_storage_id.get() if mode == "w" else None,
    )
    self._local.graph = anyio.from_thread.run(transaction.__aenter__)
    state = put_state.get() if kwargs.get("request") == "PUT" else None
    observed_resource = None
    try:
      if mode == "w":
        anyio.from_thread.run(
          self.graph.prepare_write,
          kwargs.get("request"),
          kwargs.get("path", "").strip("/"),
          kwargs.get("to_path", "").strip("/"),
        )
      if state is not None:
        parent, _, href = kwargs["path"].strip("/").rpartition("/")
        collection = self.graph.collections.get(parent)
        if collection is not None and self.graph.is_resource_put(collection, href):
          observed_resource = collection.items, href
          previous = collection.items.get(href)
          state.previous = previous.content.text if previous is not None else None
      if kwargs.get("request") == "MOVE":
        current = next(iter(self.discover(kwargs["path"])), None)
        expected = move_etag.get()
        if current is not None and expected not in ("*", current.etag):
          raise DAVPreconditionError("MOVE requires the current ETag")
      yield
    except BaseException as error:
      anyio.from_thread.run(transaction.__aexit__, type(error), error, error.__traceback__)
      raise
    else:
      anyio.from_thread.run(transaction.__aexit__, None, None, None)
      if state is not None and observed_resource is not None:
        items, observed_href = observed_resource
        stored = items.get(observed_href)
        state.stored = stored.content.text if stored is not None else None
      if self.graph.enqueued_writeback:
        from inkcre_core.business.job import JobManager

        anyio.from_thread.run(JobManager.notify_worker)
    finally:
      del self._local.graph

  def discover(self, path, depth="0", child_context_manager=None, user_groups=None):
    path = path.strip("/")
    parent, _, href = path.rpartition("/")
    anyio.from_thread.run(self.graph.get_collections, (path, parent))
    value = self.graph.collections.get(path)
    if not path:
      value = Collection(CollectionContent(path="", props={}))
    if value is None:
      collection = self.graph.collections.get(parent)
      if collection is not None:
        for _, item in DAVCollection(self, collection).get_multi((href,)):
          if item is not None:
            yield item
      return
    result = DAVCollection(self, value)
    yield result
    if depth == "0":
      return
    yield from result.get_all()
    anyio.from_thread.run(self.graph.get_child_collections, path)
    for name, collection in sorted(self.graph.collections.items()):
      if name.rpartition("/")[0] == path and name != path:
        yield DAVCollection(self, collection)

  def create_collection(self, href, items=None, props=None):
    path = href.strip("/")
    anyio.from_thread.run(self.graph.get_collections, (path,))
    previous = self.graph.collections.get(path)
    if previous is not None and items is None and props is None:
      return DAVCollection(self, previous), {}, []
    if previous is not None:
      raise storage.ComponentExistsError(path)
    value = Collection(
      CollectionContent(path=path, props=dict(props or {})),
      block_id=previous.block_id if previous else None,
    )
    collection = DAVCollection(self, value)
    for item in items or ():
      suffix = ".vcf" if collection.tag == "VADDRESSBOOK" else ".ics"
      collection.upload(uuid4().hex + suffix, item)
    replaced = (
      {item.href: item for item in DAVCollection(self, previous).get_all() if item.href}
      if previous
      else {}
    )
    self.graph.changed = True
    self.graph.collections[path] = value
    return collection, replaced, list(value.items)

  def move(self, item, to_collection, to_href):
    source = self.graph.collections[item.collection.path]
    target = self.graph.collections[to_collection.path]
    anyio.from_thread.run(self.graph.get_items, (source, target), None)
    self.graph.changed = True
    resource = source.items.pop(item.href)
    resource.content.href = to_href
    resource.modified = datetime.now(UTC)
    target.items[to_href] = resource
    source.modified = target.modified = resource.modified

  def verify(self):
    with self.acquire_lock("r"):
      anyio.from_thread.run(partial(self.graph.load, lock=False))
      for collection in self.graph.collections.values():
        for item in DAVCollection(self, collection).get_all():
          item.prepare()
    return True
