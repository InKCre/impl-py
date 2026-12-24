from collections import Counter
from collections.abc import Container, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from itertools import batched
import json

from app.business.info_base.resolver import ResolverManager
from app.business.info_base.resolver.inspection import detect_media_type
from app.business.info_base.storage import StorageManager, WritableStorage
from app.business.info_base.storage.postgresql import PostgreSQLBinaryStorage
from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationModel
from inkcre_core.persistence.info_base.repository import (
  PublicationFeed,
  PublicationRevision,
)
from inkcre_core.schemas.info_base.query import BlockQueryFilters, ResolverEquality
from .codec import PropertyValue, compose, extract, resource_uid
from .read_cache import DAVText, DAVTextCache
from .schema import (
  CALENDAR,
  COLLECTION,
  CONTACT,
  LEGACY_CALENDAR,
  LEGACY_COLLECTION,
  LEGACY_CONTACT,
  MEMBER,
  PROPERTY_PREFIX,
  Collection,
  CollectionContent,
  GraphContent,
  PropertyLink,
  Resource,
  ResourceContent,
)

COLLECTION_RESOLVERS = (COLLECTION, LEGACY_COLLECTION)
LEGACY_RESOURCES = (LEGACY_CALENDAR, LEGACY_CONTACT)
RESOURCE_RESOLVERS = (CALENDAR, CONTACT, *LEGACY_RESOURCES)
SYNC_PREFIX = "https://inkcre.dev/caldav/sync/v2/"
SYNC_FEED = PublicationFeed(
  name=SYNC_PREFIX,
  membership=MEMBER,
  property_prefix=PROPERTY_PREFIX,
  projected_resolvers=(CALENDAR, CONTACT),
  ignored_content_keys=("nextcloud",),
  member_field=(RESOURCE_RESOLVERS, "href"),
)


@dataclass
class BoundProperty:
  relation: RelationModel
  field: PropertyValue


def _property_identity(field: PropertyValue):
  link = field.link
  alarm = link.alarm if link.name == "DESCRIPTION" else None
  return link.component, alarm, link.name, field.value, link.representation


def _reference_counts(properties: Iterable[PropertyValue]):
  return Counter(
    _property_identity(field)
    for field in properties
    if field.link.representation == "reference"
  )


def _collection_fingerprint(collection: Collection, digest: str) -> str:
  content = collection.content
  payload = (collection.block_id, content.path, content.props, digest)
  encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
  return sha256(encoded).hexdigest()


def _publication_revision(collection: Collection, revision: str) -> PublicationRevision:
  scope = sha256(collection.content.path.encode()).hexdigest()
  return PublicationRevision(scope, revision)


def resource_text(block: BlockModel) -> str:
  if block.resolver in LEGACY_RESOURCES:
    return ResourceContent.model_validate_json(block.content).text
  return GraphContent.model_validate_json(block.content).remainder


async def semantic_value(block: BlockModel, uow: GraphUnitOfWork, *, lock=False):
  if block.resolver in RESOURCE_RESOLVERS:
    return resource_uid(resource_text(block))
  if block.storage is None:
    if block.resolver != "core.text.v1":
      raise ValueError("DAV inline property must use the text resolver")
    return block.content
  storage = StorageManager.from_record(await uow.storage.get(block.storage))
  if isinstance(storage, PostgreSQLBinaryStorage):
    return await storage.read_content(block.storage_pointer, uow.storage, lock=lock)
  if not isinstance(storage, WritableStorage):
    raise ValueError("DAV embedded properties require writable storage")
  return await storage.read_content(block.storage_pointer, uow.storage)


class DAVGraph:
  def __init__(
    self,
    uow: GraphUnitOfWork,
    *,
    writable: bool = False,
    attachment_storage_id: int | None = None,
  ):
    self.uow = uow
    self.writable = writable
    self.attachment_storage_id = (
      -4 if attachment_storage_id is None else attachment_storage_id
    )
    self.changed = False
    self.collections: dict[str, Collection] = {}
    self.resources: dict[int, Resource] = {}
    self.original: dict[int, tuple[str, str]] = {}
    self.collection_content: dict[int, CollectionContent] = {}
    self.members: dict[tuple[int, int], int] = {}
    self.properties: dict[int, list[BoundProperty]] = {}
    self.writeback: list[tuple[Collection, Resource]] = []
    self.enqueued_writeback = False
    self._known_paths: set[str] = set()
    self._complete_members: set[int] = set()
    self._publication_digests: dict[int, str] = {}
    self._checked_publications: set[int] = set()
    self._member_updates: dict[int, datetime | None] = {}
    self._owners: dict[int, int] = {}
    self._put_path: str | None = None
    self.put_resource: tuple[Collection, Resource] | None = None
    self._put_members: tuple[tuple[RelationModel, BlockModel], ...] | None = None
    self._put_uids: dict[int, str] | None = None

  async def load(self, *, lock: bool = False) -> None:
    collections = await self.uow.blocks.get_by_resolvers(COLLECTION_RESOLVERS, lock=lock)
    self._add_collections(collections)
    objects = await self.uow.blocks.get_by_resolvers(RESOURCE_RESOLVERS, lock=lock)
    relations = await self.uow.relations.get_outgoing_many(
      tuple(self.collection_content), content=MEMBER, lock=lock
    )
    await self._load_resources(objects, lock=lock)
    self._attach_members(relations)
    self._complete_members.update(self.collection_content)

  async def get_collections(
    self, paths: Iterable[str] = (), *, prefix: str | None = None
  ) -> None:
    paths = {path for path in paths if path and path not in self._known_paths}
    self._add_collections(
      await self.uow.blocks.find_json_field_many(
        COLLECTION_RESOLVERS, "path", values=paths, prefix=prefix, lock=self.writable
      )
    )
    self._known_paths.update(paths)

  async def get_child_collections(self, path: str) -> None:
    await self.get_collections(prefix=path + "/" if path else "")

  def _add_collections(self, blocks: Iterable[BlockModel]) -> None:
    for block in blocks:
      block_id = block.id
      if block_id is None or block.storage is not None:
        raise ValueError("DAV roots require persisted inline blocks")
      if block_id in self.collection_content:
        continue
      content = CollectionContent.model_validate_json(block.content)
      self.original[block_id] = (block.resolver, block.content)
      self.collection_content[block_id] = content
      self._known_paths.add(content.path)
      if not content.published:
        continue
      if content.path in self.collections:
        raise ValueError("Duplicate DAV collection path")
      self.collections[content.path] = Collection(
        content, block_id, modified=block.updated_at
      )

  async def prepare_write(self, method: str | None, path: str, destination: str) -> None:
    parent = path.rpartition("/")[0]
    target_parent = destination.rpartition("/")[0]
    await self.get_collections(
      (path, parent, destination, target_parent),
      prefix=path + "/" if method == "DELETE" and path else None,
    )
    if method == "PUT" and path not in self.collections:
      self._put_path = path
    if method == "DELETE" and path in self.collections:
      await self.get_items(
        collection
        for name, collection in self.collections.items()
        if name == path or name.startswith(path + "/")
      )
    elif method in ("PUT", "DELETE", "MOVE"):
      paths = (path, destination) if method == "MOVE" else (path,)
      members = [
        (self.collections[parent], href)
        for item_path in paths
        if item_path not in self.collections
        for parent, _, href in (item_path.rpartition("/"),)
        if parent in self.collections
      ]
      await self.get_items(
        (collection for collection, _ in members), tuple({href for _, href in members})
      )

  def is_resource_put(self, collection: Collection, href: str | None = None) -> bool:
    if self._put_path is None or not collection.content.props.get("tag"):
      return False
    parent, _, basename = self._put_path.rpartition("/")
    return parent == collection.content.path and (href is None or href == basename)

  async def has_put_uid(self, collection: Collection, uid: str) -> bool:
    return uid in (await self._put_member_uids(collection)).values()

  async def _put_member_roots(
    self, collection: Collection
  ) -> tuple[tuple[RelationModel, BlockModel], ...]:
    assert collection.block_id is not None
    if self._put_members is None:
      self._put_members = await self.uow.relations.get_outgoing_blocks(
        (collection.block_id,), MEMBER, lock=True
      )
    return self._put_members

  async def _put_member_uids(self, collection: Collection) -> dict[int, str]:
    if self._put_uids is None:
      self._put_uids = {}
      for _, block in await self._put_member_roots(collection):
        assert block.id is not None
        self._put_uids[block.id] = resource_uid(resource_text(block))
    return self._put_uids

  async def get_items(
    self, collections: Iterable[Collection], hrefs: tuple[str, ...] | None = None
  ) -> None:
    ids = {
      collection.block_id
      for collection in collections
      if collection.block_id is not None
      and collection.block_id not in self._complete_members
    }
    if not ids or hrefs == ():
      return
    rows = await self.uow.relations.get_outgoing_blocks(
      ids,
      MEMBER,
      target_field=(RESOURCE_RESOLVERS, "href", hrefs) if hrefs is not None else None,
      lock=self.writable,
    )
    await self._load_resources((block for _, block in rows), lock=self.writable)
    self._attach_members(link for link, _ in rows)
    if hrefs is None:
      self._complete_members.update(ids)

  async def read_item_texts(
    self, collection: Collection, cache: DAVTextCache
  ) -> tuple[list[tuple[str, datetime, DAVText]], int | None]:
    """Return the rows and cache hits, or None if no cache lookup was needed."""
    block_id = collection.block_id
    assert block_id is not None
    if block_id in self._complete_members:
      rows = [
        (href, resource.modified, DAVText(resource.content.text))
        for href, resource in sorted(collection.items.items())
      ]
      return rows, None
    resolvers = (
      (CONTACT, LEGACY_CONTACT)
      if collection.content.props.get("tag") == "VADDRESSBOOK"
      else (CALENDAR, LEGACY_CALENDAR)
    )
    members = await self.uow.relations.publication_member_revisions(
      block_id,
      membership=MEMBER,
      property_prefix=PROPERTY_PREFIX,
      projected_resolvers=(CALENDAR, CONTACT),
      ignored_content_keys=("nextcloud",),
      member_field=(resolvers, "href"),
    )
    revisions = {}
    bodies = {}
    for href, updated_at, revision in members:
      if href is None:
        raise ValueError("DAV resource type differs from collection or is missing its href")
      if href in revisions:
        raise ValueError("Duplicate DAV resource href")
      revisions[href] = (updated_at, revision)
      body = cache.get(revision) if revision is not None else None
      if body is not None:
        bodies[href] = body

    missing = revisions.keys() - bodies.keys()
    # Only project the whole collection on a cold read. Sparse misses should
    # still load just the changed members, even in a very large collection.
    inline = {}
    if missing and not bodies and CALENDAR in resolvers:
      inline = {
        href: text
        for href, text in await self.uow.relations.inline_publication_values(
          block_id, feed=SYNC_FEED, resolver=CALENDAR, field="remainder"
        )
        if text.startswith("BEGIN:VCALENDAR\r\n")
      }
    full = missing - inline.keys()
    await self.get_items(
      (collection,),
      None if full and len(full) == len(revisions) else tuple(full),
    )
    for href in missing:
      _, revision = revisions[href]
      body = DAVText(
        inline[href] if href in inline else collection.items[href].content.text
      )
      bodies[href] = body
      if revision is not None:
        cache.remember(revision, body)
    self._member_updates[block_id] = max((row[1] for row in members), default=None)
    rows = [(href, revisions[href][0], bodies[href]) for href in sorted(bodies)]
    return rows, len(rows) - len(missing)

  async def _load_resources(self, objects: Iterable[BlockModel], *, lock: bool) -> None:
    roots = {}
    for block in objects:
      if (
        block.id is None
        or block.storage is not None
        or block.resolver not in RESOURCE_RESOLVERS
      ):
        raise ValueError("DAV resource roots require persisted inline blocks")
      if block.id not in self.resources:
        roots[block.id] = block
    relations = await self.uow.relations.get_outgoing_many(
      tuple(roots), content_prefix=None if lock else PROPERTY_PREFIX, lock=lock
    )
    property_relations = [
      link for link in relations if link.content.startswith(PROPERTY_PREFIX)
    ]
    target_ids = sorted({r.to_ for r in property_relations} - roots.keys())
    dependencies = {
      block.id: block
      for page in batched(target_ids, 1000)
      for block in await self.uow.blocks.get_many(page, lock=lock)
    }
    if len(dependencies) != len(target_ids):
      raise ValueError("DAV property target is missing")
    values = {}
    for target_id in sorted({r.to_ for r in property_relations}):
      block = roots.get(target_id) or dependencies[target_id]
      values[target_id] = await semantic_value(block, self.uow, lock=lock)
    for relation in property_relations:
      field = PropertyValue(
        PropertyLink.from_relation(relation.content), values[relation.to_]
      )
      self.properties.setdefault(relation.from_, []).append(BoundProperty(relation, field))

    for block_id, block in roots.items():
      self.original[block_id] = (block.resolver, block.content)
      nextcloud = None
      resync = 0
      if block.resolver in LEGACY_RESOURCES:
        content = ResourceContent.model_validate_json(block.content)
      else:
        canonical = GraphContent.model_validate_json(block.content)
        nextcloud = canonical.nextcloud
        resync = canonical.resync
        content = ResourceContent(
          href=canonical.href,
          text=compose(
            canonical.remainder, [p.field for p in self.properties.get(block_id, [])]
          ),
        )
      self.resources[block_id] = Resource(
        content,
        CONTACT if block.resolver in (CONTACT, LEGACY_CONTACT) else CALENDAR,
        block_id,
        block.updated_at,
        nextcloud,
        resync,
      )

  def _attach_members(self, relations: Iterable[RelationModel]) -> None:
    by_id = {collection.block_id: collection for collection in self.collections.values()}
    for relation in relations:
      pair = (relation.from_, relation.to_)
      collection = by_id.get(relation.from_)
      if collection is None:
        continue
      if pair in self.members:
        if self.members[pair] != relation.id:
          raise ValueError("Duplicate DAV membership")
        continue
      resource = self.resources.get(relation.to_)
      if resource is None or relation.to_ in self._owners:
        raise ValueError("DAV published resource must have one collection owner")
      if resource.content.href in collection.items:
        raise ValueError("Duplicate DAV resource href")
      expected = (
        CONTACT if collection.content.props.get("tag") == "VADDRESSBOOK" else CALENDAR
      )
      if resource.resolver != expected:
        raise ValueError("DAV resource type differs from collection")
      collection.items[resource.content.href] = resource
      collection.modified = max(collection.modified, resource.modified)
      self._owners[relation.to_] = relation.from_
      assert relation.id is not None
      self.members[pair] = relation.id

  async def last_modified(self, collection: Collection):
    block_id = collection.block_id
    if block_id is None or block_id in self._complete_members:
      return collection.modified
    updates = {} if self.writable else self._member_updates
    if block_id not in updates:
      ids = self._sibling_ids(collection, updates) - self._complete_members
      latest_by_id = await self.uow.relations.max_outgoing_block_updates(ids, MEMBER)
      updates.update((candidate, latest_by_id.get(candidate)) for candidate in ids)
    latest = updates[block_id]
    return max(latest, collection.modified) if latest is not None else collection.modified

  def _sibling_ids(self, collection: Collection, known: Container[int]) -> set[int]:
    block_id = collection.block_id
    assert block_id is not None
    if self.writable:
      return {block_id}
    parent = collection.content.path.rpartition("/")[0]
    return {block_id} | {
      sibling.block_id
      for path, sibling in self.collections.items()
      if sibling.block_id is not None
      and sibling.block_id not in known
      and sibling.content.props.get("tag")
      and path.rpartition("/")[0] == parent
    }

  async def collection_fingerprint(self, collection: Collection) -> str:
    block_id = collection.block_id
    assert block_id is not None
    digests = {} if self.writable else self._publication_digests
    if block_id not in digests:
      digests.update(
        await self.uow.relations.publication_digests(
          self._sibling_ids(collection, digests),
          membership=MEMBER,
          property_prefix=PROPERTY_PREFIX,
          projected_resolvers=(CALENDAR, CONTACT),
          ignored_content_keys=("nextcloud",),
        )
      )
    return _collection_fingerprint(collection, digests[block_id])

  async def sync_publication(
    self, collection: Collection, revision: str, previous_revision: str | None
  ) -> tuple[str, ...]:
    block_id = collection.block_id
    assert block_id is not None
    if previous_revision is None:
      if block_id not in self._checked_publications:
        siblings = self._sibling_ids(collection, self._checked_publications)
        # Depth-1 discovery already fingerprints sibling collections as a batch.
        revisions = {
          cid: _publication_revision(
            candidate,
            _collection_fingerprint(candidate, self._publication_digests[cid]),
          )
          for candidate in self.collections.values()
          if (cid := candidate.block_id) is not None
          and cid in siblings
          and cid in self._publication_digests
        }
        await self.uow.relations.retain_publications(SYNC_FEED, revisions)
        self._checked_publications.update(revisions)
      return ()
    return await self.uow.relations.sync_publication(
      block_id,
      feed=SYNC_FEED,
      current_revision=_publication_revision(collection, revision),
      previous_revision=previous_revision,
    )

  async def save(self) -> None:
    if self.put_resource is not None:
      await self._save_resource_put(*self.put_resource)
    else:
      await self._save_collections()

    if self.writeback:
      from .writeback import enqueue_writeback

      for collection, resource in self.writeback:
        await enqueue_writeback(self.uow, collection, resource)
      self.enqueued_writeback = True

  def _extract_resource(self, resource: Resource) -> tuple[str, list[PropertyValue]]:
    existing = (
      self.properties.get(resource.block_id, ()) if resource.block_id is not None else ()
    )
    return extract(
      resource.content.text,
      linked_descriptions=(p.field for p in existing),
      preserve_inline=True,
    )

  async def _save_collections(self) -> None:
    memberships = set()
    active_collections = set()
    resources = dict(self.resources)
    for collection in self.collections.values():
      collection.block_id = await self._save_block(
        collection.block_id, COLLECTION, collection.content.model_dump_json()
      )
      active_collections.add(collection.block_id)
      for resource in collection.items.values():
        remainder, _ = self._extract_resource(resource)
        resource.block_id = await self._save_resource_root(resource, remainder)
        resources[resource.block_id] = resource
        memberships.add((collection.block_id, resource.block_id))

    scopes: dict[int, dict[str, list[int]]] = {}
    for collection in self.collections.values():
      uids: dict[str, list[int]] = {}
      for resource in collection.items.values():
        assert resource.block_id is not None
        uid = resource_uid(resource.content.text)
        if uid:
          uids.setdefault(uid, []).append(resource.block_id)
      for resource in collection.items.values():
        assert resource.block_id is not None
        scopes[resource.block_id] = uids
    for block_id, resource in resources.items():
      remainder, properties = self._extract_resource(resource)
      await self._save_resource_root(resource, remainder)
      await self._save_properties(block_id, properties, scopes.get(block_id, {}))

    await self.uow.relations.delete_many(
      tuple(
        relation_id for pair, relation_id in self.members.items() if pair not in memberships
      )
    )
    for from_id, to_id in memberships - self.members.keys():
      await self.uow.relations.create(from_id, to_id, MEMBER)
    for block_id, content in self.collection_content.items():
      if block_id not in active_collections and (
        content.published or self.original[block_id][0] == LEGACY_COLLECTION
      ):
        await self._save_block(
          block_id,
          COLLECTION,
          content.model_copy(update={"published": False}).model_dump_json(),
        )

  async def _save_resource_put(self, collection: Collection, resource: Resource) -> None:
    assert collection.block_id is not None
    await self._save_block(
      collection.block_id, COLLECTION, collection.content.model_dump_json()
    )
    remainder, incoming = self._extract_resource(resource)
    if (
      resource.block_id is not None
      and self.original[resource.block_id][0] in (CALENDAR, CONTACT)
      and _reference_counts(incoming)
      <= _reference_counts(
        prop.field for prop in self.properties.get(resource.block_id, [])
      )
      and not await self.uow.relations.has_member_migration_or_external_link(
        collection.block_id,
        MEMBER,
        legacy_resolvers=LEGACY_RESOURCES,
        link_prefix=PROPERTY_PREFIX,
        link_match=("representation", "reference"),
      )
    ):
      block_id = await self._save_resource_root(resource, remainder)
      await self._save_properties(block_id, incoming, {})
      return

    members = await self._put_member_roots(collection)
    legacy = [
      (link, block)
      for link, block in members
      if block.resolver in LEGACY_RESOURCES and block.id != resource.block_id
    ]
    await self._load_resources((block for _, block in legacy), lock=True)
    resources = [resource, *(self.resources[link.to_] for link, _ in legacy)]
    dirty_ids = {item.block_id for item in resources}
    reference_links = [
      link
      for page in batched(
        (link.to_ for link, _ in members if link.to_ not in dirty_ids), 1000
      )
      for link in await self.uow.relations.get_outgoing_many(
        page, content_prefix=PROPERTY_PREFIX, lock=True
      )
      if json.loads(link.content[len(PROPERTY_PREFIX) :]).get("representation")
      == "reference"
    ]
    fields = []
    new_resource = resource.block_id is None
    for item in resources:
      item_remainder, properties = (
        (remainder, incoming) if item is resource else self._extract_resource(item)
      )
      item.block_id = await self._save_resource_root(item, item_remainder)
      fields.append((item.block_id, properties))

    uids: dict[str, list[int]] = {}
    if reference_links or any(
      prop.link.representation == "reference" for _, props in fields for prop in props
    ):
      by_id = await self._put_member_uids(collection)
      assert resource.block_id is not None
      by_id[resource.block_id] = resource_uid(resource.content.text)
      for block_id, uid in by_id.items():
        if uid:
          uids.setdefault(uid, []).append(block_id)
      await self._rebind_put_references(reference_links, by_id, uids)

    for block_id, properties in fields:
      await self._save_properties(block_id, properties, uids)
    if new_resource:
      assert resource.block_id is not None
      await self.uow.relations.create(collection.block_id, resource.block_id, MEMBER)

  async def _rebind_put_references(
    self, links: list[RelationModel], by_id: dict[int, str], uids: dict[str, list[int]]
  ) -> None:
    external_ids = sorted({link.to_ for link in links} - by_id.keys())
    for page in batched(external_ids, 1000):
      for block in await self.uow.blocks.get_many(page, lock=True):
        value = await semantic_value(block, self.uow, lock=True)
        if not isinstance(value, str) or block.id is None:
          raise ValueError("DAV reference requires a UID value")
        by_id[block.id] = value
    for link in links:
      candidates = uids.get(by_id[link.to_], ())
      if len(candidates) == 1 and candidates[0] != link.to_:
        assert link.id is not None
        await self.uow.relations.update(link.id, to_=candidates[0])

  async def _save_properties(self, root_id, properties, uids):
    old = list(self.properties.get(root_id, []))
    for field in properties:
      link = field.link
      identity = _property_identity(field)
      match = next((p for p in old if _property_identity(p.field) == identity), None)
      target_id = match.relation.to_ if match else None
      if link.representation == "reference":
        targets = uids.get(field.value, [])
        if len(targets) == 1:
          target_id = targets[0]
      if target_id is None:
        target_id = await self._create_value(field)
      if match is not None:
        old.remove(match)
        if match.relation.content != link.to_relation() or match.relation.to_ != target_id:
          assert match.relation.id is not None
          await self.uow.relations.update(
            match.relation.id, to_=target_id, content=link.to_relation()
          )
      else:
        await self.uow.relations.create(root_id, target_id, link.to_relation())
    await self.uow.relations.delete_many(
      tuple(p.relation.id for p in old if p.relation.id is not None)
    )

  async def _create_value(self, field: PropertyValue) -> int:
    if isinstance(field.value, str):
      block = await self.uow.blocks.create(
        BlockForm(resolver="core.text.v1", content=field.value)
      )
    else:
      storage = await StorageManager.resolve_write_target(
        self.attachment_storage_id, self.uow.storage
      )
      resolver = (
        ResolverManager.match_media_type(field.link.media_type)
        or ResolverManager.match_media_type(detect_media_type(field.value))
        or "core.file.v1"
      )
      async with storage.prepare_write(field.value) as write_pointer:
        block = await self.uow.blocks.create(
          BlockForm(
            resolver=resolver,
            content=await write_pointer(self.uow.storage),
            storage=storage.storage_id,
          )
        )
    assert block.id is not None
    return block.id

  async def _save_block(self, block_id: int | None, resolver: str, content: str) -> int:
    if block_id is None:
      block = await self.uow.blocks.create(BlockForm(resolver=resolver, content=content))
      assert block.id is not None
      self.original[block.id] = (resolver, content)
      return block.id
    if self.original[block_id] != (resolver, content):
      await self.uow.blocks.edit_block(block_id, content=content, resolver=resolver)
      self.original[block_id] = (resolver, content)
    return block_id

  async def republish_task(self, resource: Resource) -> None:
    """Advance only the publication, without rewriting properties or queuing a PUT."""
    assert resource.block_id is not None
    resolver, content = self.original[resource.block_id]
    if resolver == LEGACY_CALENDAR:
      return
    envelope = GraphContent.model_validate_json(content)
    envelope.resync += 1
    resource.resync = envelope.resync
    await self._save_block(
      resource.block_id, resolver, envelope.model_dump_json(exclude_none=True)
    )

  async def _save_resource_root(self, resource: Resource, remainder: str) -> int:
    content = GraphContent(
      href=resource.content.href,
      remainder=remainder,
      nextcloud=resource.nextcloud,
      resync=resource.resync,
    ).model_dump_json(exclude_none=True)
    return await self._save_block(resource.block_id, resource.resolver, content)


@asynccontextmanager
async def dav_transaction(
  mode: str, *, writeback_enabled: bool = False, attachment_storage_id: int | None = None
):
  scope = (
    graph_uow(admit_jobs=True)
    if writeback_enabled
    else graph_uow(repeatable_read=mode == "r")
  )
  async with scope as uow:
    if mode == "w":
      await uow.blocks.acquire_transaction_lock("extensions.caldav.v1")
    graph = DAVGraph(uow, writable=mode == "w", attachment_storage_id=attachment_storage_id)
    yield graph
    if graph.changed:
      await graph.save()


async def remove_resync_markers() -> int:
  """Prepare for downgrade to a strict calendar reader predating resync."""
  async with dav_transaction("w") as graph:
    blocks = graph.uow.blocks
    marked = await blocks.find_json_field_many((CALENDAR,), "resync", prefix="", lock=True)
    for block in marked:
      assert block.id is not None
      envelope = GraphContent.model_validate_json(block.content)
      envelope.resync = 0
      await blocks.edit_block(block.id, content=envelope.model_dump_json(exclude_none=True))
    return len(marked)


async def migrate_legacy_graph() -> None:
  """Atomically promote existing resources, keeping root IDs and external relations."""
  async with dav_transaction("w") as graph:
    for resolver in (LEGACY_COLLECTION, *LEGACY_RESOURCES):
      legacy = await graph.uow.blocks.query_blocks(
        BlockQueryFilters(resolver=ResolverEquality(eq=resolver)), limit=1, after=None
      )
      if legacy:
        await graph.load(lock=True)
        await graph.save()
        return
