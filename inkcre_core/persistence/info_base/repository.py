from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
import random
import typing
from typing import Optional as Opt
import sqlalchemy
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID, aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable
import sqlmodel

from inkcre_core.database_contract import INTERNAL_SCHEMA
from inkcre_core.persistence.repository import Repository
from inkcre_core.utils.types_ import Undefined, _undefined
from inkcre_core.schemas.info_base.aggregation import (
  RelationAggregate,
  RelationAggregateQuery,
)
from inkcre_core.schemas.info_base.block import BlockID, BlockMetadata, ResolverType
from inkcre_core.schemas.info_base.relation import (
  RelationCreateForm,
  RelationID,
  RelationMetadata,
  RelationModel,
  normalize_relation_keywords,
)
from inkcre_core.schemas.info_base.storage import StorageBlobModel, StorageID, StorageModel
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.persistence.discovery import metadata_page
from inkcre_core.persistence.info_base.aggregation import aggregate_relations
from inkcre_core.persistence.info_base.graph import (
  component_edges_query,
  incident_edges_query,
  path_neighbors_query,
)
from inkcre_core.persistence.info_base.filters import block_predicates, safe_jsonb
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection


_PUBLICATION_HISTORY_LIMIT = 16
_PUBLICATION_SNAPSHOTS = sqlalchemy.Table(
  "publication_snapshots",
  sqlalchemy.MetaData(),
  sqlalchemy.Column("source", sqlalchemy.Integer),
  sqlalchemy.Column("feed", sqlalchemy.Text),
  sqlalchemy.Column("scope", sqlalchemy.Text),
  sqlalchemy.Column("revision", sqlalchemy.Text),
  sqlalchemy.Column("members", JSONB),
  sqlalchemy.Column("captured_at", sqlalchemy.DateTime(timezone=True)),
  schema=INTERNAL_SCHEMA,
)


@dataclass(frozen=True)
class PublicationRevision:
  scope: str
  revision: str


def _publication_keys(revisions: dict[BlockID, PublicationRevision]):
  return [
    (source, version.scope, version.revision) for source, version in revisions.items()
  ]


@dataclass(frozen=True)
class PublicationFeed:
  name: str
  membership: str
  property_prefix: str
  projected_resolvers: tuple[str, ...]
  ignored_content_keys: tuple[str, ...]
  member_field: tuple[tuple[str, ...], str]

  def _members(self, sources: typing.Collection[BlockID]):
    rows = _publication_member_projection(
      sources,
      self.membership,
      self.property_prefix,
      self.projected_resolvers,
      self.ignored_content_keys,
      self.member_field,
    )
    compact_digest = sqlalchemy.func.encode(
      sqlalchemy.func.decode(rows.c.digest, "hex"), "base64"
    )
    return (
      sqlalchemy.select(
        rows.c.collection_id,
        sqlalchemy.func.jsonb_object_agg_unique(rows.c.address, compact_digest).label(
          "members"
        ),
      )
      .group_by(rows.c.collection_id)
      .subquery()
    )


def _publication_changes(current, previous):
  def entries(snapshot, alias):
    return (
      sqlalchemy.func.jsonb_each_text(snapshot).table_valued("key", "value").alias(alias)
    )

  before = entries(previous, "previous_members")
  after = entries(current, "current_members")
  address = sqlalchemy.func.coalesce(before.c.key, after.c.key)
  return (
    sqlalchemy.select(address)
    .select_from(before.join(after, before.c.key == after.c.key, full=True))
    .where(before.c.value.is_distinct_from(after.c.value))
    .order_by(address)
  )


def _block_json() -> sqlalchemy.ColumnElement[dict[str, object] | None]:
  return safe_jsonb(sqlmodel.col(BlockModel.content))


def _is_file_content(content):
  pointer = sqlalchemy.func.jsonb_extract_path(content, "pointer")
  metadata = sqlalchemy.func.jsonb_extract_path(content, "file_metadata")
  return sqlalchemy.and_(
    sqlmodel.col(BlockModel.storage).is_not(None),
    sqlalchemy.func.jsonb_typeof(pointer) == "string",
    sqlalchemy.func.jsonb_typeof(metadata) == "object",
    content
    == sqlalchemy.func.jsonb_build_object("pointer", pointer, "file_metadata", metadata),
  )


def _inline_json_text(resolvers: typing.Collection[str], field: str):
  return sqlalchemy.case(
    (
      sqlalchemy.and_(
        sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)),
        sqlmodel.col(BlockModel.storage).is_(None),
      ),
      _block_json()[field].astext,
    )
  )


def _sha256_text(value):
  return sqlalchemy.func.encode(
    sqlalchemy.func.sha256(sqlalchemy.func.convert_to(value, "UTF8")), "hex"
  )


def _publication_block_digests(block_ids, projected_resolvers, ignored_content_keys):
  content = sqlmodel.col(BlockModel.content)
  json_content = safe_jsonb(content)
  projected = sqlalchemy.case(
    (
      sqlalchemy.and_(
        sqlmodel.col(BlockModel.resolver).in_(tuple(projected_resolvers)),
        sqlmodel.col(BlockModel.storage).is_(None),
        sqlalchemy.func.jsonb_typeof(json_content) == "object",
      ),
      sqlalchemy.cast(
        json_content.op("-")(
          sqlalchemy.literal(list(ignored_content_keys), type_=ARRAY(sqlalchemy.Text()))
        ),
        sqlalchemy.Text,
      ),
    ),
    else_=content,
  )
  pointer_json = sqlalchemy.case(
    (_is_file_content(json_content), safe_jsonb(json_content["pointer"].astext)),
    else_=json_content,
  )
  pointer = sqlalchemy.case(
    (
      sqlmodel.col(StorageModel.type) == "postgresql_binary",
      pointer_json["blob_id"].astext,
    )
  )
  blob_id = sqlalchemy.case(
    (
      sqlalchemy.func.pg_input_is_valid(pointer, "uuid"),
      sqlalchemy.cast(pointer, UUID),
    )
  )
  revision = sqlalchemy.func.jsonb_build_array(
    BlockModel.id,
    BlockModel.resolver,
    BlockModel.storage,
    StorageModel.type,
    projected,
    sqlalchemy.func.encode(sqlalchemy.func.sha256(StorageBlobModel.data), "hex"),
  )
  return (
    sqlalchemy.select(
      sqlmodel.col(BlockModel.id).label("id"),
      _sha256_text(sqlalchemy.cast(revision, sqlalchemy.Text)).label("digest"),
      sqlalchemy.or_(
        sqlmodel.col(BlockModel.storage).is_(None),
        (sqlmodel.col(StorageModel.type) == "postgresql_binary").is_(True),
      ).label("snapshot_backed"),
    )
    .select_from(BlockModel)
    .outerjoin(
      StorageModel, sqlmodel.col(StorageModel.id) == sqlmodel.col(BlockModel.storage)
    )
    .outerjoin(StorageBlobModel, sqlmodel.col(StorageBlobModel.id) == blob_id)
    .where(sqlmodel.col(BlockModel.id).in_(block_ids))
    .cte("publication_block_digests")
  )


def _publication_dependencies(
  collection_ids: typing.Collection[BlockID],
  membership: str,
  property_prefix: str,
  projected_resolvers: typing.Collection[str],
  ignored_content_keys: typing.Collection[str],
):
  requested = sqlalchemy.select(
    sqlalchemy.func.unnest(
      sqlalchemy.literal(list(set(collection_ids)), type_=ARRAY(sqlalchemy.Integer()))
    ).label("id")
  ).cte("publication_collections")
  members = (
    sqlalchemy.select(
      sqlmodel.col(RelationModel.from_block_id).label("collection_id"),
      sqlmodel.col(RelationModel.to_block_id).label("block_id"),
      sqlmodel.col(RelationModel.id).label("relation_id"),
    )
    .where(
      sqlmodel.col(RelationModel.from_block_id).in_(sqlalchemy.select(requested.c.id)),
      sqlmodel.col(RelationModel.content) == membership,
    )
    .cte("publication_members")
  )
  properties = (
    sqlalchemy.select(
      sqlmodel.col(RelationModel.from_block_id).label("member_id"),
      sqlmodel.col(RelationModel.to_block_id).label("target_id"),
      sqlmodel.col(RelationModel.id).label("relation_id"),
      sqlmodel.col(RelationModel.content).label("content"),
    )
    .where(
      sqlmodel.col(RelationModel.from_block_id).in_(sqlalchemy.select(members.c.block_id)),
      sqlmodel.col(RelationModel.content).startswith(property_prefix, autoescape=True),
    )
    .cte("publication_properties")
  )
  block_ids = sqlalchemy.select(members.c.block_id).union(
    sqlalchemy.select(properties.c.target_id)
  )
  blocks = _publication_block_digests(block_ids, projected_resolvers, ignored_content_keys)
  edge = sqlalchemy.func.jsonb_build_array(
    properties.c.member_id, properties.c.content, properties.c.target_id, blocks.c.digest
  )
  members_with_digests = sqlalchemy.select(
    members.c.collection_id,
    members.c.block_id.label("member_id"),
    members.c.relation_id.label("membership_id"),
    sqlalchemy.literal(0).label("kind"),
    members.c.relation_id,
    blocks.c.digest,
    blocks.c.snapshot_backed,
  ).join(blocks, blocks.c.id == members.c.block_id)
  properties_with_digests = (
    sqlalchemy.select(
      members.c.collection_id,
      members.c.block_id.label("member_id"),
      members.c.relation_id.label("membership_id"),
      sqlalchemy.literal(1).label("kind"),
      properties.c.relation_id,
      _sha256_text(sqlalchemy.cast(edge, sqlalchemy.Text)).label("digest"),
      blocks.c.snapshot_backed,
    )
    .join(properties, properties.c.member_id == members.c.block_id)
    .join(blocks, blocks.c.id == properties.c.target_id)
  )
  dependencies = members_with_digests.union_all(properties_with_digests).subquery()
  return requested, dependencies


def _aggregate_publication_digests(dependencies):
  return sqlalchemy.func.string_agg(
    dependencies.c.digest,
    aggregate_order_by(
      sqlalchemy.literal(""), dependencies.c.kind, dependencies.c.relation_id
    ),
  )


def _publication_member_projection(  # noqa: PLR0913
  collection_ids,
  membership,
  property_prefix,
  projected_resolvers,
  ignored_content_keys,
  member_field,
):
  _, dependencies = _publication_dependencies(
    collection_ids, membership, property_prefix, projected_resolvers, ignored_content_keys
  )
  fingerprints = (
    sqlalchemy.select(
      dependencies.c.collection_id,
      dependencies.c.member_id,
      _sha256_text(_aggregate_publication_digests(dependencies)).label("digest"),
      sqlalchemy.func.bool_and(dependencies.c.snapshot_backed).label("snapshot_backed"),
    )
    .group_by(
      dependencies.c.collection_id, dependencies.c.member_id, dependencies.c.membership_id
    )
    .subquery()
  )
  return (
    sqlalchemy.select(
      fingerprints.c.collection_id,
      _inline_json_text(*member_field).label("address"),
      fingerprints.c.digest,
      fingerprints.c.snapshot_backed,
      sqlmodel.col(BlockModel.updated_at),
    )
    .select_from(fingerprints)
    .join(BlockModel, sqlmodel.col(BlockModel.id) == fingerprints.c.member_id)
    .subquery()
  )


def _matches_content(
  resolver: ResolverType, content: str
) -> sqlalchemy.ColumnElement[bool]:
  return (sqlmodel.col(BlockModel.resolver) == resolver) & (
    sqlmodel.col(BlockModel.content) == content
  )


def _has_outgoing(
  content: str, *, target: BlockID | None = None
) -> sqlalchemy.ColumnElement[bool]:
  statement = sqlmodel.select(RelationModel.id).where(
    RelationModel.from_block_id == BlockModel.id, RelationModel.content == content
  )
  if target is not None:
    statement = statement.where(RelationModel.to_block_id == target)
  return sqlalchemy.exists(statement)


async def _patch[Row: (BlockModel, RelationModel)](
  session: AsyncSession,
  model: type[Row],
  key: int,
  **fields: str | int | None | Undefined,
) -> Row:
  """Write only changes against the initial read. Return the database's whole row."""
  row = await session.get(model, key, populate_existing=True)
  if row is not None:
    changes = {
      name: value
      for name, value in fields.items()
      if value is not _undefined and value != getattr(row, name)
    }
    if not changes:
      return row
    row = await session.scalar(
      sqlalchemy.update(model)
      .where(sqlmodel.col(model.id) == key)
      .values(**changes)
      .returning(model)
      .execution_options(populate_existing=True)
    )
  if row is None:
    raise ValueError(f"{model.__name__.removesuffix('Model')} not found")
  return row


_BLOCK_METADATA = sqlalchemy.select(
  sqlmodel.col(BlockModel.id),
  sqlmodel.col(BlockModel.resolver),
  sqlmodel.col(BlockModel.storage),
  sqlmodel.col(BlockModel.created_at),
  sqlmodel.col(BlockModel.updated_at),
)


def _has_active_outgoing_prefix(
  prefix: str, *, target: BlockID
) -> sqlalchemy.ColumnElement[bool]:
  statement = sqlmodel.select(RelationModel.id).where(
    RelationModel.from_block_id == BlockModel.id,
    RelationModel.to_block_id == target,
    sqlmodel.col(RelationModel.content).startswith(prefix, autoescape=True),
    sqlmodel.col(RelationModel.updated_at) >= sqlmodel.col(BlockModel.updated_at),
  )
  return sqlalchemy.exists(statement)


class BlockRepository(Repository):
  async def create_many(self, forms: Iterable[BlockForm]) -> tuple[BlockModel, ...]:
    """Bulk insert producer fields and return persistent Blocks in input order."""
    fields = set(BlockForm.model_fields)
    values = [form.model_dump(include=fields) for form in forms]
    if not values:
      return ()
    await self._session.flush()
    statement = sqlalchemy.insert(BlockModel).returning(
      BlockModel, sort_by_parameter_order=True
    )
    return tuple(await self._session.scalars(statement, values))

  async def get_many(
    self, block_ids: typing.Collection[BlockID], *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    """Return existing Blocks, acquiring requested row locks in identity order."""
    if not block_ids:
      return ()
    statement = sqlmodel.select(BlockModel).where(
      sqlmodel.col(BlockModel.id).in_(tuple(block_ids))
    )
    if lock:
      statement = statement.order_by(sqlmodel.col(BlockModel.id)).with_for_update()
    return tuple(await self._session.scalars(statement))

  async def metadata(
    self, block_ids: typing.Collection[BlockID]
  ) -> dict[BlockID, BlockMetadata]:
    if not block_ids:
      return {}
    statement = _BLOCK_METADATA.where(sqlmodel.col(BlockModel.id).in_(set(block_ids)))
    return {row.id: BlockMetadata(*row) for row in await self._session.execute(statement)}

  async def existing_ids(self, block_ids: typing.Collection[BlockID]) -> set[BlockID]:
    """Check membership without transferring Block contents."""
    if not block_ids:
      return set()
    key = sqlmodel.col(BlockModel.id)
    statement = sqlmodel.select(key).where(key.in_(tuple(block_ids)))
    return {value for value in await self._session.scalars(statement) if value is not None}

  async def without_outgoing_ids(
    self, block_ids: list[BlockID], content: str
  ) -> set[BlockID]:
    """Find requested sources without the given kind of edge."""
    key = sqlmodel.col(BlockModel.id)
    ids = sqlalchemy.literal(block_ids, type_=ARRAY(sqlalchemy.Integer()))
    statement = sqlalchemy.select(key).where(
      key == sqlalchemy.any_(ids), ~_has_outgoing(content)
    )
    return {value for value in await self._session.scalars(statement) if value is not None}

  async def content_with_outgoing_ids(
    self, block_ids: list[BlockID], content: str
  ) -> dict[BlockID, tuple[ResolverType, str, tuple[BlockID | None, ...]]]:
    """Project the edges beside each source, preserving duplicate and null targets."""
    links = (
      sqlalchemy.select(sqlalchemy.func.array_agg(sqlmodel.col(RelationModel.to_block_id)))
      .where(
        sqlmodel.col(RelationModel.from_block_id) == BlockModel.id,
        sqlmodel.col(RelationModel.content) == content,
      )
      .scalar_subquery()
    )
    key = sqlmodel.col(BlockModel.id)
    ids = sqlalchemy.literal(block_ids, type_=ARRAY(sqlalchemy.Integer()))
    statement = sqlmodel.select(
      BlockModel.id, BlockModel.resolver, BlockModel.content, links
    ).where(key == sqlalchemy.any_(ids))
    return {
      source: (resolver, raw, tuple(targets or ()))
      for source, resolver, raw, targets in await self._session.execute(statement)
    }

  async def query_blocks(
    self,
    filters: BlockQueryFilters,
    *,
    limit: int,
    after: int | None,
  ) -> list[dict]:
    return await metadata_page(
      self._session,
      _BLOCK_METADATA.where(*block_predicates(filters)),
      BlockModel.id,
      limit=limit,
      after=after,
    )

  async def has_resolver_prefix(self, prefix: str) -> bool:
    statement = (
      sqlmodel.select(BlockModel.id)
      .where(sqlmodel.col(BlockModel.resolver).startswith(prefix, autoescape=True))
      .limit(1)
    )
    return await self._session.scalar(statement) is not None

  @staticmethod
  def _by_resolvers(
    resolvers: typing.Collection[str],
  ) -> sqlalchemy.Select[tuple[BlockModel]]:
    return sqlmodel.select(BlockModel).where(
      sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers))
    )

  async def get_by_resolvers(
    self, resolvers: typing.Collection[str], *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    if not resolvers:
      return ()
    statement = self._by_resolvers(resolvers)
    if lock:
      statement = statement.order_by(sqlmodel.col(BlockModel.id)).with_for_update()
    return tuple(await self._session.scalars(statement))

  async def scan_by_resolvers(
    self, resolvers: typing.Collection[str], visit: typing.Callable[[BlockModel], None]
  ) -> None:
    """Visit matching blocks in one query. Finish the scan before issuing writes."""
    if resolvers:
      await self._scan(self._by_resolvers(resolvers), visit)

  async def get_by_file_origin(
    self, origin: str, *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    content = _block_json()
    statement = sqlmodel.select(BlockModel).where(
      _is_file_content(content),
      sqlalchemy.func.jsonb_extract_path_text(content, "file_metadata", "origin") == origin,
    )
    if lock:
      statement = statement.order_by(sqlmodel.col(BlockModel.id)).with_for_update()
    return tuple(
      block
      for block in await self._session.scalars(statement)
      if (metadata := block.file_metadata) is not None and metadata.origin == origin
    )

  async def save_many(self, blocks: Iterable[BlockModel]) -> None:
    self._session.add_all(blocks)
    await self._session.flush()

  async def get_random_many(self, count: int) -> tuple[BlockModel, ...]:
    """Return up to count distinct random Blocks."""
    if count <= 0:
      return ()
    return tuple(
      (
        await self._session.scalars(
          sqlmodel.select(BlockModel).order_by(sqlmodel.func.random()).limit(count)
        )
      ).all()
    )

  async def get_random(self) -> Opt[BlockModel]:
    """Return one existing Block without transferring all identities."""
    block_id_column = sqlmodel.col(BlockModel.id)
    count = (
      await self._session.scalars(sqlmodel.select(sqlmodel.func.count(block_id_column)))
    ).one()
    if count == 0:
      return None
    offset = random.SystemRandom().randrange(count)
    return (
      await self._session.scalars(
        sqlmodel.select(BlockModel).order_by(block_id_column).offset(offset).limit(1)
      )
    ).one()

  async def lock_resolver(self, block_id: BlockID) -> ResolverType | None:
    """Lock the block for update without retrieving its payload."""
    statement = sqlmodel.select(BlockModel.resolver).where(BlockModel.id == block_id)
    return await self._one_or_none(statement, lock=True)

  async def get(self, block_id: BlockID, *, lock: bool = False) -> Opt[BlockModel]:
    statement = sqlmodel.select(BlockModel).where(BlockModel.id == block_id)
    return await self._one_or_none(statement, lock=lock)

  async def save(self, block: BlockModel) -> None:
    self._session.add(block)
    await self._session.flush()

  async def edit_block(
    self,
    block_id: BlockID,
    content: Opt[str] = None,
    resolver: Opt[ResolverType] = None,
    storage: Opt[StorageID] | Undefined = _undefined,
  ) -> BlockModel:
    """编辑块"""
    return await _patch(
      self._session,
      BlockModel,
      block_id,
      content=_undefined if content is None else content,
      resolver=_undefined if resolver is None else resolver,
      storage=storage,
    )

  async def delete(self, block_id: BlockID) -> bool:
    """Delete a block, within the surrounding transaction."""
    key = sqlmodel.col(BlockModel.id)
    statement = sqlalchemy.delete(BlockModel).where(key == block_id).returning(key)
    return await self._session.scalar(statement) is not None

  async def get_recent(
    self, num: int = 10, resolver: Opt[ResolverType] = None
  ) -> tuple[BlockModel, ...]:
    """获取最新的块

    按创建时间倒序排序。

    :param num: 获取的块数量
    :param resolver: 限定解析器类型, None则不限定
    """
    statement = (
      sqlmodel.select(BlockModel).order_by(sqlmodel.desc(BlockModel.created_at)).limit(num)
    )
    if resolver:
      statement = statement.where(BlockModel.resolver == resolver)
    return tuple((await self._session.scalars(statement)).all())

  async def create(self, form: BlockForm) -> BlockModel:
    return (await self.create_many((form,)))[0]

  async def find_content(self, resolver: str, content: str) -> BlockModel | None:
    statement = sqlmodel.select(BlockModel).where(_matches_content(resolver, content))
    return (await self._session.scalars(statement)).one_or_none()

  async def matching_content(self, resolver: str, content: str) -> tuple[BlockModel, ...]:
    statement = sqlmodel.select(BlockModel).where(_matches_content(resolver, content))
    return tuple(await self._session.scalars(statement))

  async def matching_content_ids(
    self, resolver: ResolverType, content: str
  ) -> tuple[BlockID, ...]:
    statement = sqlmodel.select(BlockModel.id).where(_matches_content(resolver, content))
    return tuple(key for key in await self._session.scalars(statement) if key is not None)

  async def content_match_flags(
    self, block_ids: typing.Collection[BlockID], resolver: ResolverType, content: str
  ) -> dict[BlockID, bool]:
    """Keep non-matching blocks distinguishable from missing ones."""
    key = sqlmodel.col(BlockModel.id)
    statement = sqlalchemy.select(key, _matches_content(resolver, content)).where(
      key.in_(tuple(block_ids))
    )
    return {
      block_id: exact
      for block_id, exact in await self._session.execute(statement)
      if block_id is not None
    }

  async def find_json_field(
    self,
    resolver: str,
    field: str,
    value: str,
    *,
    block_ids: typing.Collection[BlockID] | None = None,
  ) -> tuple[BlockModel, ...]:
    from inkcre_core.utils.sql import find_by_json_field

    statement = sqlmodel.select(BlockModel).where(
      BlockModel.resolver == resolver,
      find_by_json_field(BlockModel.content, field, value),
    )
    if block_ids is not None:
      statement = statement.where(sqlmodel.col(BlockModel.id).in_(tuple(block_ids)))
    return tuple(await self._session.scalars(statement))

  async def find_json_field_many(  # noqa: PLR0913
    self,
    resolvers: typing.Collection[str],
    field: str,
    values: typing.Collection[str] = (),
    *,
    prefix: str | None = None,
    case_sensitive: bool = True,
    lock: bool = False,
  ) -> tuple[BlockModel, ...]:
    """Match exact values or a literal prefix in resolver-owned inline JSON."""
    if not resolvers or (not values and prefix is None):
      return ()
    value = _inline_json_text(resolvers, field)
    if not case_sensitive:
      value = sqlalchemy.func.lower(value)
      values = tuple(item.lower() for item in values)
      if prefix is not None:
        prefix = prefix.lower()
    matches: list[sqlalchemy.ColumnElement[bool]] = (
      [value.in_(tuple(values))] if values else []
    )
    if prefix is not None:
      matches.append(value.startswith(prefix, autoescape=True))
    statement = (
      sqlmodel.select(BlockModel)
      .where(
        sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)), sqlalchemy.or_(*matches)
      )
      .order_by(sqlmodel.col(BlockModel.id))
    )
    if lock:
      statement = statement.with_for_update()
    return tuple(await self._session.scalars(statement))

  async def acquire_transaction_lock(self, namespace: str, *, shared: bool = False) -> None:
    """Serialize an owning use case until its surrounding transaction ends."""
    function = (
      sqlmodel.func.pg_advisory_xact_lock_shared
      if shared
      else sqlmodel.func.pg_advisory_xact_lock
    )
    await self._session.execute(
      sqlmodel.select(function(sqlmodel.func.hashtextextended(namespace, 0)))
    )

  async def get_related(
    self, block_id: BlockID, *, content: str, outgoing: bool = True
  ) -> BlockModel | None:
    endpoint = RelationModel.from_block_id if outgoing else RelationModel.to_block_id
    other = RelationModel.to_block_id if outgoing else RelationModel.from_block_id
    statement = (
      sqlmodel.select(BlockModel)
      .join(RelationModel, sqlmodel.col(BlockModel.id) == other)
      .where(
        endpoint == block_id,
        RelationModel.content == content,
      )
      .limit(1)
    )
    return (await self._session.scalars(statement)).first()

  async def get_incoming_blocks(
    self,
    to_id: BlockID,
    content: str,
    *,
    resolvers: typing.Collection[str],
    json_ranges: tuple[str, typing.Collection[tuple[str, str]]] | None = None,
  ) -> tuple[BlockModel, ...]:
    """Read source Blocks of a named edge to one target, limited by resolver.

    If specified, the inline JSON text field must match at least one inclusive range.
    """
    statement = (
      sqlmodel.select(BlockModel)
      .join(RelationModel, sqlmodel.col(BlockModel.id) == RelationModel.from_block_id)
      .where(
        RelationModel.to_block_id == to_id,
        RelationModel.content == content,
        sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)),
      )
      .order_by(sqlmodel.col(BlockModel.id))
    )
    if json_ranges is not None:
      field, ranges = json_ranges
      if not ranges:
        return ()
      value = _inline_json_text(resolvers, field).collate("C")
      statement = statement.where(
        sqlalchemy.or_(
          *(sqlalchemy.and_(value >= first, value <= last) for first, last in ranges)
        )
      )
    return tuple(await self._session.scalars(statement))

  async def get_with_outgoing(
    self,
    block_ids: typing.Collection[BlockID],
    *,
    members: typing.Sequence[
      tuple[typing.Collection[BlockID], str, typing.Collection[str]]
    ] = (),
    content_prefix: str,
  ) -> tuple[tuple[BlockModel, RelationModel | None], ...]:
    """Read selected Blocks and their matching outgoing edges in one snapshot.

    Member selections add source Blocks by target IDs, edge content and source
    resolvers. Blocks with no matching outgoing edge are returned with None.
    """
    identity = sqlmodel.col(BlockModel.id)
    origin = sqlmodel.col(RelationModel.from_block_id)
    label_column = sqlmodel.col(RelationModel.content)
    selections = [
      sqlalchemy.select(identity)
      .join(RelationModel, identity == origin)
      .where(
        sqlmodel.col(RelationModel.to_block_id).in_(tuple(targets)),
        label_column == label,
        sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)),
      )
      for targets, label, resolvers in members
      if targets
    ]
    if block_ids:
      selections.append(sqlalchemy.select(identity).where(identity.in_(tuple(block_ids))))
    if not selections:
      return ()
    selection = selections[0] if len(selections) == 1 else sqlalchemy.union(*selections)
    statement = (
      sqlmodel.select(BlockModel, RelationModel)
      .outerjoin(
        RelationModel,
        sqlalchemy.and_(
          origin == identity,
          label_column.startswith(content_prefix, autoescape=True),
        ),
      )
      .where(identity.in_(selection))
      .order_by(identity, sqlmodel.col(RelationModel.id))
    )
    return tuple(
      (block, relation) for block, relation in await self._session.execute(statement)
    )

  async def select_ids(
    self,
    limit: int,
    *,
    exclude_resolvers: typing.Collection[str],
    random_order: bool = False,
  ) -> tuple[BlockID, ...]:
    statement = sqlmodel.select(BlockModel.id).where(
      sqlmodel.col(BlockModel.resolver).not_in(tuple(exclude_resolvers))
    )
    statement = (
      statement.order_by(sqlalchemy.func.random())
      if random_order
      else statement.order_by(
        sqlmodel.desc(BlockModel.updated_at), sqlmodel.desc(BlockModel.id)
      )
    )
    return tuple(
      typing.cast(BlockID, value)
      for value in await self._session.scalars(statement.limit(limit))
    )

  async def incoming_source_page(
    self,
    target: BlockID,
    content: str,
    resolver: ResolverType,
    *,
    before: BlockID | None,
    limit: int,
  ) -> tuple[tuple[BlockModel, ...], int]:
    """Count distinct matching sources before applying the cursor, even on an empty page."""
    key = sqlmodel.col(BlockModel.id)
    sources = sqlmodel.select(RelationModel.from_block_id).where(
      RelationModel.to_block_id == target, RelationModel.content == content
    )
    matches = (BlockModel.resolver == resolver, key.in_(sources))
    total = await self._session.scalar(
      sqlmodel.select(sqlalchemy.func.count(key)).where(*matches)
    )
    statement = sqlmodel.select(BlockModel).where(*matches).order_by(key.desc())
    if before is not None:
      statement = statement.where(key < before)
    rows = await self._session.scalars(statement.limit(limit))
    return tuple(rows), total or 0

  async def indexed_page_candidates(
    self,
    resolver: ResolverType,
    exclude_outgoing: str,
    order: sqlalchemy.ColumnElement[str],
    *,
    bounds: tuple[str, tuple[str, BlockID]],
    limit: int,
  ) -> tuple[BlockModel, ...]:
    """Seek indexed rows and keep every unclassified row for the original decoder."""
    key = sqlmodel.col(BlockModel.id)
    lower, before = bounds
    # A generic prepared plan must still see the partial index predicate.
    roots = sqlalchemy.select(key).where(
      sqlmodel.col(BlockModel.resolver)
      == sqlalchemy.literal(resolver, literal_execute=True),
      ~_has_outgoing(exclude_outgoing),
    )
    page = (
      roots.where(order >= lower, sqlalchemy.tuple_(order, key) < before)
      .order_by(order.desc(), key.desc())
      .limit(limit)
    )
    candidates = roots.where(order.is_(None)).union_all(page)
    statement = sqlmodel.select(BlockModel).where(key.in_(candidates)).order_by(key)
    return tuple(await self._session.scalars(statement))

  async def without_outgoing_relation(  # noqa: PLR0913
    self,
    resolvers: typing.Collection[str],
    content: str,
    *,
    limit: int | None,
    prefer_outgoing_to: tuple[str, BlockID] | None = None,
    exclude_outgoing_prefix_to: tuple[str, BlockID] | None = None,
    after_block: BlockID | None = None,
  ) -> tuple[BlockModel, ...]:
    key = sqlmodel.col(BlockModel.id)
    statement = sqlmodel.select(BlockModel).where(
      sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)), ~_has_outgoing(content)
    )
    if exclude_outgoing_prefix_to is not None:
      prefix, target = exclude_outgoing_prefix_to
      statement = statement.where(~_has_active_outgoing_prefix(prefix, target=target))
    if after_block is not None:
      statement = statement.where(key > after_block)
    if prefer_outgoing_to is not None:
      relation, target = prefer_outgoing_to
      statement = statement.order_by(_has_outgoing(relation, target=target).desc())
    statement = statement.order_by(key).limit(limit)
    return tuple(await self._session.scalars(statement))


type RelationEndpoint = typing.Literal["from", "to", "both"]


def _accept_legacy_endpoints[**P](
  write: Callable[P, Awaitable[RelationModel]],
) -> Callable[P, typing.Coroutine[object, object, RelationModel]]:
  """Keep the typed SDK signature while accepting pre-0.3.22 extension calls."""

  @wraps(write)
  async def invoke(*args: P.args, **kwargs: P.kwargs) -> RelationModel:
    normalize_relation_keywords(kwargs)
    return await write(*args, **kwargs)

  return invoke


class RelationRepository(Repository):
  def __init__(
    self,
    session: AsyncSession,
    write_publication: Callable[[Executable], Awaitable[bool]] | None = None,
  ) -> None:
    super().__init__(session)
    self._publication_writer = write_publication

  async def create_many(
    self, forms: Iterable[RelationCreateForm]
  ) -> tuple[RelationModel, ...]:
    """Bulk insert directed Relations and return them in input order."""
    fields = set(RelationCreateForm.model_fields)
    values = [form.model_dump(include=fields) for form in forms]
    if not values:
      return ()
    await self._session.flush()
    statement = sqlalchemy.insert(RelationModel).returning(
      RelationModel, sort_by_parameter_order=True
    )
    return tuple(await self._session.scalars(statement, values))

  async def get_many(
    self, relation_ids: typing.Collection[RelationID]
  ) -> tuple[RelationModel, ...]:
    """Return the existing Relations from a bounded identity set."""
    if not relation_ids:
      return ()
    statement = sqlmodel.select(RelationModel).where(
      sqlmodel.col(RelationModel.id).in_(tuple(relation_ids))
    )
    return tuple(await self._session.scalars(statement))

  async def metadata(
    self, relation_ids: typing.Collection[RelationID]
  ) -> dict[RelationID, RelationMetadata]:
    if not relation_ids:
      return {}
    statement = sqlalchemy.select(
      sqlmodel.col(RelationModel.id),
      sqlmodel.col(RelationModel.from_block_id),
      sqlmodel.col(RelationModel.to_block_id),
      sqlmodel.col(RelationModel.updated_at),
    ).where(sqlmodel.col(RelationModel.id).in_(set(relation_ids)))
    return {
      row.id: RelationMetadata(*row) for row in await self._session.execute(statement)
    }

  @staticmethod
  def _for_endpoints(
    block_ids: typing.Collection[BlockID],
    contents: typing.Collection[str] | None,
    endpoint: RelationEndpoint = "both",
  ) -> sqlalchemy.Select[tuple[RelationModel]]:
    ids = sqlalchemy.any_(
      sqlalchemy.literal(list(block_ids), type_=ARRAY(sqlalchemy.Integer()))
    )
    outgoing = sqlmodel.col(RelationModel.from_block_id) == ids
    incoming = sqlmodel.col(RelationModel.to_block_id) == ids
    if endpoint == "both":
      condition = outgoing | incoming
    else:
      condition = outgoing if endpoint == "from" else incoming
    statement = sqlmodel.select(RelationModel).where(condition)
    if contents is not None:
      statement = statement.where(sqlmodel.col(RelationModel.content).in_(tuple(contents)))
    return statement

  async def get_for_endpoints(
    self,
    block_ids: typing.Collection[BlockID],
    *,
    contents: typing.Collection[str] | None,
    endpoint: RelationEndpoint = "both",
  ) -> tuple[RelationModel, ...]:
    if not block_ids or (contents is not None and not contents):
      return ()
    statement = self._for_endpoints(block_ids, contents, endpoint)
    return tuple(await self._session.scalars(statement))

  async def scan_for_endpoints(
    self,
    block_ids: typing.Collection[BlockID],
    *,
    contents: typing.Collection[str],
    visit: typing.Callable[[RelationModel], None],
  ) -> None:
    """Visit each matching edge once, even when both endpoints are selected."""
    if block_ids and contents:
      await self._scan(self._for_endpoints(block_ids, contents), visit)

  async def read_incident_edges(
    self,
    blocks: typing.Sequence[BlockID],
    *,
    direction: GraphDirection,
    contents: tuple[str, ...] | None,
    disabled_contents: tuple[str, ...],
    limit: int,
  ) -> list[tuple[BlockID, RelationID, BlockID, BlockID, str]]:
    if not blocks:
      return []
    query = incident_edges_query(
      direction, filtered=contents is not None, excluding=bool(disabled_contents)
    )
    rows = await self._session.execute(
      query,
      {
        "block_ids": list(blocks),
        "contents": contents,
        "disabled_contents": disabled_contents,
        "edge_limit": limit,
      },
    )
    return [(node, edge, source, dest, value) for node, edge, source, dest, value in rows]

  async def delete_many(self, relation_ids: typing.Collection[RelationID]) -> None:
    if relation_ids:
      ids = sqlalchemy.literal(list(relation_ids), type_=ARRAY(sqlalchemy.Integer()))
      await self._session.execute(
        sqlalchemy.delete(RelationModel).where(
          sqlmodel.col(RelationModel.id) == sqlalchemy.any_(ids)
        )
      )

  async def has_directed_path(self, start: BlockID, target: BlockID, content: str) -> bool:
    """Check exact-content reachability without loading edges or materializing paths."""
    reached = sqlalchemy.select(sqlalchemy.literal(start).label("node")).cte(recursive=True)
    following = (
      sqlalchemy.select(sqlmodel.col(RelationModel.to_block_id))
      .join(reached, sqlmodel.col(RelationModel.from_block_id) == reached.c.node)
      .where(sqlmodel.col(RelationModel.content) == content)
    )
    # UNION on the node ID alone visits each node once, even in cyclic data.
    reached = reached.union(following)
    match = sqlalchemy.select(reached.c.node).where(reached.c.node == target).exists()
    return bool(await self._session.scalar(sqlalchemy.select(match)))

  async def missing_targets(self, source: BlockID, contents: set[str]) -> set[str]:
    """A relation with a null target does not supply content."""
    links = sqlmodel.select(RelationModel.content).where(
      RelationModel.from_block_id == source,
      sqlmodel.col(RelationModel.to_block_id).is_not(None),
      sqlmodel.col(RelationModel.content).in_(contents),
    )
    return contents.difference(await self._session.scalars(links))

  async def delete_outgoing_prefix(
    self, from_block_id: BlockID, to_block_id: BlockID, prefix: str
  ) -> None:
    await self._session.execute(
      sqlalchemy.delete(RelationModel).where(
        sqlmodel.col(RelationModel.from_block_id) == from_block_id,
        sqlmodel.col(RelationModel.to_block_id) == to_block_id,
        sqlmodel.col(RelationModel.content).startswith(prefix, autoescape=True),
      )
    )

  async def aggregate(self, query: RelationAggregateQuery) -> tuple[RelationAggregate, ...]:
    return await aggregate_relations(self._session, query)

  async def find_json_field_many(
    self, content_prefix: str, field: str, values: typing.Collection[str]
  ) -> tuple[RelationModel, ...]:
    """Look up a set of exact keys on typed edges in one pass."""
    if not values:
      return ()
    content = sqlmodel.col(RelationModel.content)
    statement = (
      sqlmodel.select(RelationModel)
      .where(
        content.startswith(content_prefix, autoescape=True),
        safe_jsonb(content)[field].astext.in_(tuple(values)),
      )
      .order_by(sqlmodel.col(RelationModel.id))
    )
    return tuple(await self._session.scalars(statement))

  async def get_outgoing_many(
    self,
    block_ids: typing.Collection[BlockID],
    *,
    to_ids: typing.Collection[BlockID] | None = None,
    content: str | None = None,
    content_prefix: str | None = None,
    lock: bool = False,
  ) -> tuple[RelationModel, ...]:
    if not block_ids:
      return ()
    statement = sqlmodel.select(RelationModel).where(
      sqlmodel.col(RelationModel.from_block_id).in_(tuple(block_ids))
    )
    if to_ids is not None:
      statement = statement.where(
        sqlmodel.col(RelationModel.to_block_id).in_(tuple(to_ids))
      )
    if content is not None:
      statement = statement.where(RelationModel.content == content)
    if content_prefix is not None:
      statement = statement.where(
        sqlmodel.col(RelationModel.content).startswith(content_prefix, autoescape=True)
      )
    if lock:
      statement = statement.order_by(sqlmodel.col(RelationModel.id)).with_for_update()
    return tuple(await self._session.scalars(statement))

  async def outgoing_integer_candidates(
    self, source: BlockID, field: str, value: int
  ) -> tuple[RelationModel, ...]:
    """Exclude only different integers. The caller checks all remaining JSON facts."""
    key = safe_jsonb(sqlmodel.col(RelationModel.content))[field].astext
    # Keep missing or non-integer keys and payloads PostgreSQL cannot decode.
    other = sqlalchemy.func.nullif(key, str(value))
    statement = sqlmodel.select(RelationModel).where(
      RelationModel.from_block_id == source,
      sqlalchemy.func.pg_input_is_valid(other, "bigint").is_not(True),
    )
    return tuple(await self._session.scalars(statement))

  async def related_blocks(
    self,
    block_id: BlockID,
    content: str,
    *,
    outgoing: bool = True,
  ) -> tuple[tuple[RelationID, BlockModel | None], ...]:
    """Return one related block per edge, preserving duplicates and missing endpoints."""
    endpoint = RelationModel.from_block_id if outgoing else RelationModel.to_block_id
    other = RelationModel.to_block_id if outgoing else RelationModel.from_block_id
    statement = (
      sqlmodel.select(RelationModel.id, BlockModel)
      .select_from(RelationModel)
      .outerjoin(BlockModel, sqlmodel.col(BlockModel.id) == other)
      .where(endpoint == block_id, RelationModel.content == content)
    )
    return tuple((key, block) for key, block in await self._session.execute(statement))

  async def outgoing_targets(
    self, source: BlockID, content: str
  ) -> tuple[BlockModel | None, ...]:
    """Keep one target per edge, including duplicates and null endpoints."""
    return tuple(block for _, block in await self.related_blocks(source, content))

  async def incoming_source_digests(
    self, target: BlockID, content: str
  ) -> tuple[tuple[RelationID, BlockID | None, ResolverType | None, str | None], ...]:
    """Return one source revision per edge, including repeated links."""
    statement = (
      sqlmodel.select(
        RelationModel.id,
        RelationModel.from_block_id,
        BlockModel.resolver,
        _sha256_text(sqlmodel.col(BlockModel.content)),
      )
      .outerjoin(BlockModel, sqlmodel.col(BlockModel.id) == RelationModel.from_block_id)
      .where(RelationModel.to_block_id == target, RelationModel.content == content)
    )
    return tuple(
      (link, source, resolver, digest)
      for link, source, resolver, digest in await self._session.execute(statement)
    )

  async def matching_source_ids(
    self,
    ids: set[BlockID],
    target: BlockID,
    relation: str,
    *,
    resolver: ResolverType,
    content: str,
  ) -> set[BlockID]:
    """Filter candidate sources by their stored text and an exact outgoing edge."""
    if not ids:
      return set()
    candidates = sqlalchemy.literal(list(ids), type_=ARRAY(sqlalchemy.Integer()))
    statement = (
      sqlmodel.select(RelationModel.from_block_id)
      .join(BlockModel, sqlmodel.col(BlockModel.id) == RelationModel.from_block_id)
      .where(
        sqlmodel.col(RelationModel.from_block_id) == sqlalchemy.any_(candidates),
        RelationModel.to_block_id == target,
        RelationModel.content == relation,
        _matches_content(resolver, content),
      )
    )
    return set(await self._session.scalars(statement))

  async def get_outgoing_blocks(
    self,
    from_ids: typing.Collection[BlockID],
    content: str,
    *,
    target_field: tuple[typing.Collection[str], str, typing.Collection[str]] | None = None,
    lock: bool = False,
    include_prefixed: bool = False,
  ) -> tuple[tuple[RelationModel, BlockModel], ...]:
    """Read outgoing edges with their targets, optionally matching inline JSON values."""
    if not from_ids:
      return ()
    content_column = sqlmodel.col(RelationModel.content)
    content_match = content_column == content
    if include_prefixed:
      content_match = sqlalchemy.or_(
        content_match,
        content_column.startswith(f"{content}:", autoescape=True),
      )
    statement = (
      sqlmodel.select(BlockModel, RelationModel)
      .join(
        RelationModel,
        sqlmodel.col(RelationModel.to_block_id) == sqlmodel.col(BlockModel.id),
      )
      .where(
        sqlmodel.col(RelationModel.from_block_id).in_(tuple(from_ids)),
        content_match,
      )
    )
    if target_field is not None:
      resolvers, field, values = target_field
      target_values = sqlalchemy.literal(list(values), type_=ARRAY(sqlalchemy.Text()))
      statement = statement.where(
        _inline_json_text(resolvers, field) == sqlalchemy.any_(target_values)
      )
    if lock:
      statement = statement.order_by(
        sqlmodel.col(BlockModel.id), sqlmodel.col(RelationModel.id)
      ).with_for_update()
    return tuple((link, block) for block, link in await self._session.execute(statement))

  async def max_outgoing_block_updates(
    self, from_ids: typing.Collection[BlockID], content: str
  ) -> dict[BlockID, datetime]:
    """Return the latest target update per source without loading target bodies."""
    source = sqlmodel.col(RelationModel.from_block_id)
    statement = (
      sqlalchemy.select(source, sqlalchemy.func.max(sqlmodel.col(BlockModel.updated_at)))
      .join(
        RelationModel,
        sqlmodel.col(RelationModel.to_block_id) == sqlmodel.col(BlockModel.id),
      )
      .select_from(BlockModel)
      .where(source.in_(tuple(from_ids)), sqlmodel.col(RelationModel.content) == content)
      .group_by(source)
    )
    return {
      source_id: latest for source_id, latest in await self._session.execute(statement)
    }

  async def publication_digests(
    self,
    collection_ids: typing.Collection[BlockID],
    *,
    membership: str,
    property_prefix: str,
    projected_resolvers: typing.Collection[str],
    ignored_content_keys: typing.Collection[str] = (),
  ) -> dict[BlockID, str]:
    """Return a digest of each set of members and their immediate property dependencies.

    Inline JSON of selected resolvers may omit producer-owned metadata. For a
    database-backed pointer, include current blob bytes even if the pointer is unchanged.
    The caller owns collection attributes and snapshot consistency.
    """
    if not collection_ids:
      return {}
    requested, dependencies = _publication_dependencies(
      collection_ids, membership, property_prefix, projected_resolvers, ignored_content_keys
    )
    fingerprints = (
      sqlalchemy.select(
        dependencies.c.collection_id,
        _aggregate_publication_digests(dependencies).label("hashes"),
      )
      .group_by(dependencies.c.collection_id)
      .subquery()
    )
    statement = sqlalchemy.select(
      requested.c.id,
      _sha256_text(sqlalchemy.func.coalesce(fingerprints.c.hashes, "")),
    ).outerjoin(fingerprints, fingerprints.c.collection_id == requested.c.id)
    return {
      collection_id: digest
      for collection_id, digest in await self._session.execute(statement)
    }

  async def publication_member_digests(  # noqa: PLR0913
    self,
    collection_id: BlockID,
    *,
    membership: str,
    property_prefix: str,
    projected_resolvers: typing.Collection[str],
    ignored_content_keys: typing.Collection[str],
    member_field: tuple[typing.Collection[str], str],
  ) -> tuple[tuple[str | None, bytes], ...]:
    """Project a member address and fingerprint without returning member bodies."""
    members = _publication_member_projection(
      (collection_id,),
      membership,
      property_prefix,
      projected_resolvers,
      ignored_content_keys,
      member_field,
    )
    statement = sqlalchemy.select(members.c.address, members.c.digest)
    return tuple(
      (address, bytes.fromhex(digest))
      for address, digest in await self._session.execute(statement)
    )

  async def retained_publications(
    self, feed: str, revisions: dict[BlockID, PublicationRevision]
  ) -> set[BlockID]:
    snapshots = _PUBLICATION_SNAPSHOTS
    statement = sqlalchemy.select(snapshots.c.source).where(
      snapshots.c.feed == feed,
      sqlalchemy.tuple_(snapshots.c.source, snapshots.c.scope, snapshots.c.revision).in_(
        _publication_keys(revisions)
      ),
    )
    return set(await self._session.scalars(statement))

  async def retain_publications(
    self, feed: PublicationFeed, revisions: dict[BlockID, PublicationRevision]
  ) -> None:
    """Record all missing baselines advertised by one discovery snapshot."""
    retained = await self.retained_publications(feed.name, revisions)
    missing = {source: rev for source, rev in revisions.items() if source not in retained}
    if not missing:
      return
    if await self._capture_publications(feed, missing):
      await self._prune_publications(feed.name, missing)
    elif len(missing) > 1:
      # One concurrently captured revision can abort the batch under repeatable
      # read. Retry the other inserts independently within the same snapshot.
      captured = {}
      for source, revision in sorted(missing.items()):
        if await self._capture_publications(feed, {source: revision}):
          captured[source] = revision
      if captured:
        await self._prune_publications(feed.name, captured)

  async def _capture_publications(
    self, feed: PublicationFeed, revisions: dict[BlockID, PublicationRevision]
  ) -> bool:
    requested = sqlalchemy.values(
      sqlalchemy.column("source", sqlalchemy.Integer),
      sqlalchemy.column("scope", sqlalchemy.Text),
      sqlalchemy.column("revision", sqlalchemy.Text),
      name="requested_publications",
    ).data(sorted(_publication_keys(revisions)))
    members = feed._members(revisions.keys())
    rows = sqlalchemy.select(
      requested.c.source,
      sqlalchemy.literal(feed.name),
      requested.c.scope,
      requested.c.revision,
      sqlalchemy.func.coalesce(members.c.members, sqlalchemy.literal({}, type_=JSONB)),
    ).outerjoin(members, members.c.collection_id == requested.c.source)
    insert = pg_insert(_PUBLICATION_SNAPSHOTS).from_select(
      ("source", "feed", "scope", "revision", "members"), rows
    )
    return await self._write_publication(insert.on_conflict_do_nothing())

  async def _prune_publications(
    self, feed: str, revisions: dict[BlockID, PublicationRevision]
  ) -> None:
    snapshots = _PUBLICATION_SNAPSHOTS
    key = sqlalchemy.tuple_(snapshots.c.source, snapshots.c.scope, snapshots.c.revision)
    ranked = (
      sqlalchemy.select(
        snapshots.c.source,
        snapshots.c.scope,
        snapshots.c.revision,
        sqlalchemy.func.row_number()
        .over(
          partition_by=snapshots.c.source,
          order_by=(
            snapshots.c.captured_at.desc(),
            snapshots.c.scope.desc(),
            snapshots.c.revision.desc(),
          ),
        )
        .label("position"),
      )
      .where(
        snapshots.c.feed == feed,
        snapshots.c.source.in_(tuple(revisions)),
        key.not_in(_publication_keys(revisions)),
      )
      .subquery()
    )
    expired = sqlalchemy.select(ranked.c.source, ranked.c.scope, ranked.c.revision).where(
      ranked.c.position >= _PUBLICATION_HISTORY_LIMIT
    )
    await self._write_publication(
      sqlalchemy.delete(snapshots).where(snapshots.c.feed == feed, key.in_(expired))
    )

  async def _write_publication(self, statement: Executable) -> bool:
    if self._publication_writer is None:
      raise RuntimeError("Archiving a publication requires a graph unit of work")
    return await self._publication_writer(statement)

  async def sync_publication(
    self,
    collection_id: BlockID,
    *,
    feed: PublicationFeed,
    current_revision: PublicationRevision,
    previous_revision: str,
  ) -> tuple[str, ...]:
    """Retain and compare member revisions in the caller's repeatable-read transaction.

    An empty previous revision requests the initial member listing.
    """
    snapshots = _PUBLICATION_SNAPSHOTS
    revision = current_revision.revision
    scope = (
      snapshots.c.source == collection_id,
      snapshots.c.feed == feed.name,
      snapshots.c.scope == current_revision.scope,
    )
    requested = {revision}
    if previous_revision:
      requested.add(previous_revision)
    known = set(
      await self._session.scalars(
        sqlalchemy.select(snapshots.c.revision).where(
          *scope, snapshots.c.revision.in_(requested)
        )
      )
    )
    if (
      previous_revision and previous_revision != revision and previous_revision not in known
    ):
      raise ValueError("Unknown publication revision")

    def members_at(key: str):
      return (
        sqlalchemy.select(snapshots.c.members)
        .where(*scope, snapshots.c.revision == key)
        .scalar_subquery()
      )

    current = members_at(revision)
    revisions = {collection_id: current_revision}
    captured = False
    if revision not in known:
      captured = await self._capture_publications(feed, revisions)
      if not captured:
        # A concurrent request can insert the same revision after our read
        # snapshot began. Continue with the state this request actually read.
        live = feed._members((collection_id,))
        current = sqlalchemy.func.coalesce(
          sqlalchemy.select(live.c.members).scalar_subquery(),
          sqlalchemy.literal({}, type_=JSONB),
        )
    changed = ()
    if previous_revision != revision:
      previous = (
        members_at(previous_revision)
        if previous_revision
        else sqlalchemy.literal({}, type_=JSONB)
      )
      changed = tuple(await self._session.scalars(_publication_changes(current, previous)))
    if captured:
      # Diff before pruning: the oldest retained revision can be this client's
      # baseline. Keep the one we are about to advertise.
      await self._prune_publications(feed.name, revisions)
    return changed

  async def inline_publication_values(
    self, collection_id: BlockID, *, feed: PublicationFeed, resolver: str, field: str
  ) -> tuple[tuple[str, str], ...]:
    """Project one text field for self-contained members of a publication."""
    source = sqlmodel.col(RelationModel.from_block_id)
    target = sqlmodel.col(RelationModel.to_block_id)
    content = sqlmodel.col(RelationModel.content)
    has_properties = (
      sqlalchemy.select(sqlmodel.col(RelationModel.id))
      .where(
        source == sqlmodel.col(BlockModel.id),
        content.startswith(feed.property_prefix, autoescape=True),
      )
      .correlate(BlockModel)
      .exists()
    )
    address = _inline_json_text(*feed.member_field)
    value = _inline_json_text((resolver,), field)
    statement = (
      sqlalchemy.select(address, value)
      .select_from(RelationModel)
      .join(BlockModel, sqlmodel.col(BlockModel.id) == target)
      .where(
        source == collection_id,
        content == feed.membership,
        ~has_properties,
        sqlmodel.col(BlockModel.resolver) == resolver,
      )
    )
    return tuple(
      (key, body)
      for key, body in await self._session.execute(statement)
      if key is not None and body is not None
    )

  async def publication_member_revisions(  # noqa: PLR0913
    self,
    collection_id: BlockID,
    *,
    membership: str,
    property_prefix: str,
    projected_resolvers: typing.Collection[str],
    ignored_content_keys: typing.Collection[str],
    member_field: tuple[typing.Collection[str], str],
  ) -> tuple[tuple[str | None, datetime, str | None], ...]:
    """Return member addresses, timestamps and revisions visible to the DB snapshot."""
    members = _publication_member_projection(
      (collection_id,),
      membership,
      property_prefix,
      projected_resolvers,
      ignored_content_keys,
      member_field,
    )
    statement = sqlalchemy.select(
      members.c.address,
      members.c.updated_at,
      sqlalchemy.case((members.c.snapshot_backed, members.c.digest)),
    )
    return tuple(
      (address, updated_at, revision)
      for address, updated_at, revision in await self._session.execute(statement)
    )

  async def has_member_migration_or_external_link(
    self,
    from_id: BlockID,
    membership: str,
    *,
    legacy_resolvers: typing.Collection[str],
    link_prefix: str,
    link_match: tuple[str, str],
  ) -> bool:
    """Check for legacy members or matching links that point outside the membership."""
    members = (
      sqlmodel.select(sqlmodel.col(RelationModel.to_block_id).label("id"))
      .where(RelationModel.from_block_id == from_id, RelationModel.content == membership)
      .cte("members")
    )
    member_ids = sqlalchemy.select(members.c.id)
    legacy = sqlmodel.select(BlockModel.id).where(
      sqlmodel.col(BlockModel.id).in_(member_ids),
      sqlmodel.col(BlockModel.resolver).in_(tuple(legacy_resolvers)),
    )
    content = sqlmodel.col(RelationModel.content)
    payload = sqlalchemy.case(
      (
        content.startswith(link_prefix, autoescape=True),
        sqlalchemy.func.substr(content, len(link_prefix) + 1),
      )
    )
    field, value = link_match
    external = sqlmodel.select(RelationModel.id).where(
      sqlmodel.col(RelationModel.from_block_id).in_(member_ids),
      sqlmodel.col(RelationModel.to_block_id).not_in(member_ids),
      sqlalchemy.cast(payload, JSONB)[field].astext == value,
    )
    return bool(
      await self._session.scalar(
        sqlalchemy.select(sqlalchemy.or_(legacy.exists(), external.exists()))
      )
    )

  async def save(self, relation: RelationModel) -> None:
    self._session.add(relation)
    await self._session.flush()

  async def remove(self, relation: RelationModel) -> None:
    await self._session.delete(relation)

  async def get_by_id(self, relation_id: RelationID) -> RelationModel | None:
    return await self._session.get(RelationModel, relation_id)

  async def get_endpoint_page(
    self,
    block_ids: typing.Collection[BlockID],
    *,
    endpoint: RelationEndpoint,
    contents: typing.Collection[str] = (),
    cursor: RelationID | None = None,
    limit: int = 21,
  ) -> tuple[RelationModel, ...]:
    """Page by descending relation ID, counting each edge once across endpoints."""
    if not block_ids or limit <= 0:
      return ()
    key = sqlmodel.col(RelationModel.id)
    page = sqlmodel.select(RelationModel).order_by(key.desc()).limit(limit)
    if contents:
      page = page.where(sqlmodel.col(RelationModel.content).in_(tuple(contents)))
    if cursor is not None:
      page = page.where(key < cursor)
    ids = tuple(block_ids)
    outgoing = page.where(sqlmodel.col(RelationModel.from_block_id).in_(ids))
    incoming = page.where(sqlmodel.col(RelationModel.to_block_id).in_(ids))
    if endpoint == "both":
      # Bound each index scan before merging. UNION counts a self-loop only once.
      merged = outgoing.union(incoming).order_by(key.desc()).limit(limit)
      return tuple(
        await self._session.scalars(sqlalchemy.select(RelationModel).from_statement(merged))
      )
    return tuple(await self._session.scalars(outgoing if endpoint == "from" else incoming))

  @staticmethod
  def _exact(
    source: BlockID, target: BlockID, content: str
  ) -> sqlalchemy.Select[tuple[RelationModel]]:
    return sqlmodel.select(RelationModel).where(
      RelationModel.from_block_id == source,
      RelationModel.to_block_id == target,
      RelationModel.content == content,
    )

  async def exists(self, source: BlockID, target: BlockID, content: str) -> bool:
    match = self._exact(source, target, content).exists()
    return bool(await self._session.scalar(sqlalchemy.select(match)))

  async def get_path_neighbors(
    self,
    block_ids: typing.Sequence[BlockID],
    *,
    endpoint: typing.Literal["from", "to"],
    contents: typing.Collection[str],
    limit: int,
  ) -> tuple[RelationModel, ...]:
    statement = path_neighbors_query(endpoint, bool(contents))
    parameters = {
      "block_ids": block_ids,
      "contents": tuple(contents),
      "neighbor_limit": limit,
    }
    return tuple(await self._session.scalars(statement, parameters))

  async def get_component_edges(
    self,
    block_ids: typing.Sequence[BlockID],
    *,
    contents: tuple[str, ...],
    limit: int,
  ) -> list[tuple[BlockID, RelationModel]]:
    """Visit each Block's outgoing then incoming Relations, newest first per side."""
    rows = await self._session.execute(
      component_edges_query(),
      {"block_ids": list(block_ids), "contents": contents, "edge_limit": limit},
    )
    return [(block, row) for block, row in rows]

  async def fetchsert(self, relation: RelationModel) -> RelationModel:
    """Reuse one exact match or insert, rejecting ambiguous duplicates."""
    match = self._exact(relation.from_block_id, relation.to_block_id, relation.content)
    existing = (await self._session.scalars(match.limit(2))).one_or_none()
    if existing is not None:
      return existing
    self._session.add(relation)
    await self._session.flush()
    return relation

  async def get(
    self,
    block_id: BlockID,
    include_in: bool = True,
    include_out: bool = True,
    content: Opt[str] = None,
  ) -> tuple[RelationModel, ...]:
    """Read matching incident edges without imposing a page order."""
    if not include_in and not include_out:
      return ()
    directions: list[sqlalchemy.ColumnElement[bool]] = []
    if include_in:
      directions.append(sqlmodel.col(RelationModel.to_block_id) == block_id)
    if include_out:
      directions.append(sqlmodel.col(RelationModel.from_block_id) == block_id)
    statement = sqlmodel.select(RelationModel).where(sqlalchemy.or_(*directions))
    if content is not None:
      statement = statement.where(RelationModel.content == content)
    return tuple(await self._session.scalars(statement))

  @_accept_legacy_endpoints
  async def update(
    self,
    relation_id: RelationID,
    *,
    from_block_id: BlockID | Undefined = _undefined,
    to_block_id: BlockID | Undefined = _undefined,
    content: str | Undefined = _undefined,
  ) -> RelationModel:
    """Update selected relation facts in the surrounding transaction."""
    return await _patch(
      self._session,
      RelationModel,
      relation_id,
      from_block_id=from_block_id,
      to_block_id=to_block_id,
      content=content,
    )

  async def delete(self, relation_id: RelationID) -> bool:
    """Delete a relation, within the surrounding transaction."""
    key = sqlmodel.col(RelationModel.id)
    statement = sqlalchemy.delete(RelationModel).where(key == relation_id).returning(key)
    return await self._session.scalar(statement) is not None

  @_accept_legacy_endpoints
  async def create(
    self, from_block_id: BlockID, to_block_id: BlockID, content: str
  ) -> RelationModel:
    form = RelationCreateForm(
      from_block_id=from_block_id, to_block_id=to_block_id, content=content
    )
    return (await self.create_many((form,)))[0]

  async def random_incoming_sources(
    self, block_id: BlockID, content: str, limit: int
  ) -> tuple[BlockID, ...]:
    return tuple(
      await self._session.scalars(
        sqlmodel.select(RelationModel.from_block_id)
        .where(RelationModel.to_block_id == block_id, RelationModel.content == content)
        .order_by(sqlalchemy.func.random())
        .limit(limit)
      )
    )

  async def recent(
    self, limit: int, *, contents: typing.Collection[str] = ()
  ) -> tuple[RelationModel, ...]:
    statement = (
      sqlmodel.select(RelationModel)
      .order_by(sqlmodel.desc(RelationModel.updated_at), sqlmodel.desc(RelationModel.id))
      .limit(limit)
    )
    if contents:
      statement = statement.where(sqlmodel.col(RelationModel.content).in_(tuple(contents)))
    return tuple(await self._session.scalars(statement))
