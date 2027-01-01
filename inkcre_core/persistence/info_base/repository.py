from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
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
from inkcre_core.schemas.info_base.block import BlockID, ResolverType
from inkcre_core.schemas.info_base.relation import RelationID
from inkcre_core.schemas.info_base.storage import StorageBlobModel, StorageID, StorageModel
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel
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


def _incoming_blocks(to_id: BlockID, content: str, resolvers: typing.Collection[str]):
  # Materialize source IDs once. Before ANALYZE catches up after a bulk import,
  # a join can otherwise rescan every incoming edge for every matching Block.
  sources = sqlalchemy.select(sqlmodel.col(RelationModel.from_)).where(
    sqlmodel.col(RelationModel.to_) == to_id,
    sqlmodel.col(RelationModel.content) == content,
  )
  ids = sqlalchemy.func.array(sources.scalar_subquery(), type_=ARRAY(sqlalchemy.Integer))
  return sqlalchemy.select(BlockModel).where(
    sqlmodel.col(BlockModel.id) == sqlalchemy.any_(ids),
    sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)),
  )


type _JSONFilters = typing.Sequence[
  tuple[str, typing.Literal["eq", "gte", "lte"], str | None]
]


def _matching_incoming_json(
  to_id: BlockID,
  content: str,
  resolver: ResolverType,
  filters: _JSONFilters,
  columns: Iterable[str],
):
  # Extract all filter, sort and result fields in one pass over each document.
  names = dict.fromkeys([*(key for key, *_ in filters), *columns])
  matches = _incoming_blocks(to_id, content, (resolver,))
  if not names:
    return matches, {}
  fields = (
    sqlalchemy.func.jsonb_to_record(_block_json())
    .table_valued(*(sqlalchemy.column(key, JSONB) for key in names))
    .render_derived(with_types=True)
  )
  matches = matches.join(fields, sqlalchemy.true())
  for key, op, value in filters:
    if value is None:
      continue
    # An empty JSON path extracts a scalar as text, leaving projected JSON intact.
    field = fields.c[key][()].astext.collate("C")
    match op:
      case "eq":
        matches = matches.where(field == value)
      case "gte":
        matches = matches.where(field >= value)
      case "lte":
        matches = matches.where(field <= value)
  return matches, fields.c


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
  json_content = _block_json()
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
      sqlmodel.col(RelationModel.from_).label("collection_id"),
      sqlmodel.col(RelationModel.to_).label("block_id"),
      sqlmodel.col(RelationModel.id).label("relation_id"),
    )
    .where(
      sqlmodel.col(RelationModel.from_).in_(sqlalchemy.select(requested.c.id)),
      sqlmodel.col(RelationModel.content) == membership,
    )
    .cte("publication_members")
  )
  properties = (
    sqlalchemy.select(
      sqlmodel.col(RelationModel.from_).label("member_id"),
      sqlmodel.col(RelationModel.to_).label("target_id"),
      sqlmodel.col(RelationModel.id).label("relation_id"),
      sqlmodel.col(RelationModel.content).label("content"),
    )
    .where(
      sqlmodel.col(RelationModel.from_).in_(sqlalchemy.select(members.c.block_id)),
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


def _has_outgoing(
  content: str, *, target: BlockID | None = None
) -> sqlalchemy.ColumnElement[bool]:
  statement = sqlmodel.select(RelationModel.id).where(
    RelationModel.from_ == BlockModel.id, RelationModel.content == content
  )
  if target is not None:
    statement = statement.where(RelationModel.to_ == target)
  return sqlalchemy.exists(statement)


def _has_active_outgoing_prefix(
  prefix: str, *, target: BlockID
) -> sqlalchemy.ColumnElement[bool]:
  statement = sqlmodel.select(RelationModel.id).where(
    RelationModel.from_ == BlockModel.id,
    RelationModel.to_ == target,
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

  async def query_blocks(
    self,
    filters: BlockQueryFilters,
    *,
    limit: int,
    after: int | None,
  ) -> list[dict]:
    return await metadata_page(
      self._session,
      sqlalchemy.select(
        sqlmodel.col(BlockModel.id),
        sqlmodel.col(BlockModel.resolver),
        sqlmodel.col(BlockModel.storage),
        sqlmodel.col(BlockModel.created_at),
        sqlmodel.col(BlockModel.updated_at),
      ).where(*block_predicates(filters)),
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

  async def get_by_resolvers(
    self, resolvers: typing.Collection[str], *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    if not resolvers:
      return ()
    statement = sqlmodel.select(BlockModel).where(
      sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers))
    )
    if lock:
      statement = statement.order_by(sqlmodel.col(BlockModel.id)).with_for_update()
    return tuple(await self._session.scalars(statement))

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
    block = await self.get(block_id)
    if block is None:
      raise ValueError("Block not found")
    if content is not None:
      block.content = content
    if resolver is not None:
      block.resolver = resolver
    if storage is not _undefined:
      block.storage = typing.cast(StorageID | None, storage)
    await self._save_and_refresh(block)
    return block

  async def delete(self, block_id: BlockID) -> bool:
    """Delete a block, within the surrounding transaction."""
    block = await self.get(block_id)
    if block is None:
      return False
    await self._session.delete(block)
    await self._session.flush()
    return True

  async def delete_unlinked(self, block_ids: typing.Collection[BlockID]) -> None:
    """Retire owned Blocks only if no references remain after detaching membership."""
    if not block_ids:
      return
    block = sqlmodel.col(BlockModel.id)
    linked = sqlalchemy.exists().where(
      sqlalchemy.or_(
        sqlmodel.col(RelationModel.from_) == block, sqlmodel.col(RelationModel.to_) == block
      )
    )
    await self._session.execute(
      sqlalchemy.delete(BlockModel)
      .where(block.in_(tuple(block_ids)), ~linked)
      .execution_options(synchronize_session=False)
    )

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
    return (
      await self._session.scalars(
        sqlmodel.select(BlockModel).where(
          BlockModel.resolver == resolver,
          BlockModel.content == content,
        )
      )
    ).one_or_none()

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
    endpoint = RelationModel.from_ if outgoing else RelationModel.to_
    other = RelationModel.to_ if outgoing else RelationModel.from_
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
    statement = _incoming_blocks(to_id, content, resolvers).order_by(
      sqlmodel.col(BlockModel.id)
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

  async def incoming_json_fields(
    self,
    to_id: BlockID,
    content: str,
    resolver: ResolverType,
    *,
    filters: _JSONFilters,
    fields: typing.Sequence[str] = (),
  ) -> list[dict[str, typing.Any]]:
    """Read just the matching Block IDs and selected JSON values in ID order."""
    matches, columns = _matching_incoming_json(to_id, content, resolver, filters, fields)
    identity = sqlmodel.col(BlockModel.id)
    statement = matches.with_only_columns(
      identity, *(columns[key] for key in fields)
    ).order_by(identity)
    return [dict(row) for row in (await self._session.execute(statement)).mappings()]

  async def incoming_json_page(  # noqa: PLR0913
    self,
    to_id: BlockID,
    content: str,
    resolver: ResolverType,
    *,
    filters: _JSONFilters,
    order_by: typing.Sequence[tuple[str, typing.Literal["text", "number"]]],
    offset: int,
    limit: int,
  ) -> tuple[tuple[BlockModel, ...], int]:
    """Page a resolver's JSON objects in ascending field order, then by Block ID.

    Text uses bytewise ordering. A None filter is omitted, and null numbers
    sort as zero. The count includes all matches even on a past-end page.
    """
    matches, fields = _matching_incoming_json(
      to_id, content, resolver, filters, (key for key, _ in order_by)
    )
    identity = sqlmodel.col(BlockModel.id)
    # Share only sort keys and IDs between the count and page. Fetch full
    # Block content after LIMIT and preserve the count if the page is empty.
    keys = []
    for key, kind in order_by:
      value = fields[key][()].astext
      keys.append(
        value.collate("C")
        if kind == "text"
        else sqlalchemy.func.coalesce(sqlalchemy.cast(value, sqlalchemy.Numeric), 0)
      )
    candidates = matches.with_only_columns(*keys, identity).cte("candidates")
    count = (
      sqlalchemy.select(sqlalchemy.func.count().label("total"))
      .select_from(candidates)
      .subquery()
    )
    page = (
      sqlalchemy.select(candidates)
      .order_by(*candidates.c)
      # The API accepts arbitrarily large past-end offsets. PostgreSQL uses int8.
      .offset(min(offset, 2**63 - 1))
      .limit(limit)
      .subquery()
    )
    statement = (
      sqlalchemy.select(BlockModel, count.c.total)
      .select_from(count)
      .outerjoin(page, sqlalchemy.true())
      .outerjoin(BlockModel, identity == page.c.id)
      .order_by(*page.c)
    )
    rows = (await self._session.execute(statement)).all()
    return tuple(block for block, _ in rows if block is not None), rows[0][1]

  async def get_incoming_block_page(
    self,
    to_ids: typing.Collection[BlockID],
    *,
    resolvers: typing.Collection[str],
    limit: int,
    before: BlockID | None = None,
  ) -> tuple[BlockModel, ...]:
    """Page distinct incoming source Blocks by descending Block ID and resolver."""
    if not to_ids or not resolvers:
      return ()
    related = sqlmodel.select(sqlmodel.col(RelationModel.from_).label("block_id")).where(
      sqlmodel.col(RelationModel.to_).in_(tuple(to_ids))
    )
    if before is not None:
      related = related.where(RelationModel.from_ < before)
    members = related.distinct().subquery()
    statement = (
      sqlmodel.select(BlockModel)
      .join(members, sqlmodel.col(BlockModel.id) == members.c.block_id)
      .where(sqlmodel.col(BlockModel.resolver).in_(tuple(resolvers)))
      .order_by(sqlmodel.col(BlockModel.id).desc())
      .limit(limit)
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
    origin = sqlmodel.col(RelationModel.from_)
    label_column = sqlmodel.col(RelationModel.content)
    selections = [
      sqlalchemy.select(identity)
      .join(RelationModel, identity == origin)
      .where(
        sqlmodel.col(RelationModel.to_).in_(tuple(targets)),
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

  async def matching_content(self, resolver: str, content: str) -> tuple[BlockModel, ...]:
    return tuple(
      await self._session.scalars(
        sqlmodel.select(BlockModel).where(
          BlockModel.resolver == resolver, BlockModel.content == content
        )
      )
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
    sources = sqlmodel.select(RelationModel.from_).where(
      RelationModel.to_ == target, RelationModel.content == content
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
    return tuple(
      (
        await self._session.scalars(
          sqlmodel.select(RelationModel).where(
            sqlmodel.col(RelationModel.id).in_(tuple(relation_ids))
          )
        )
      ).all()
    )

  async def get_for_endpoints(
    self, block_ids: typing.Collection[BlockID], *, contents: typing.Collection[str] | None
  ) -> tuple[RelationModel, ...]:
    if not block_ids or (contents is not None and not contents):
      return ()
    statement = sqlmodel.select(RelationModel).where(
      sqlalchemy.or_(
        sqlmodel.col(RelationModel.from_).in_(tuple(block_ids)),
        sqlmodel.col(RelationModel.to_).in_(tuple(block_ids)),
      ),
    )
    if contents is not None:
      statement = statement.where(sqlmodel.col(RelationModel.content).in_(tuple(contents)))
    return tuple(await self._session.scalars(statement))

  async def read_incident_edges(  # noqa: PLR0913
    self,
    blocks: typing.Sequence[BlockID],
    *,
    direction: GraphDirection,
    contents: tuple[str, ...] | None,
    disabled_contents: tuple[str, ...],
    limit: int,
    after: RelationID | None = None,
  ) -> list[tuple[BlockID, RelationID, BlockID, BlockID, str]]:
    if not blocks:
      return []
    query = incident_edges_query(
      direction,
      filtered=contents is not None,
      excluding=bool(disabled_contents),
      resume=after is not None,
    )
    rows = await self._session.execute(
      query,
      {
        "block_ids": list(blocks),
        "contents": contents,
        "disabled_contents": disabled_contents,
        "after_edge": after,
        "edge_limit": limit,
      },
    )
    return [(node, edge, source, dest, value) for node, edge, source, dest, value in rows]

  async def delete_many(self, relation_ids: typing.Collection[RelationID]) -> None:
    if relation_ids:
      await self._session.execute(
        sqlalchemy.delete(RelationModel).where(
          sqlmodel.col(RelationModel.id).in_(tuple(relation_ids))
        )
      )

  async def delete_outgoing_prefix(self, from_: BlockID, to_: BlockID, prefix: str) -> None:
    await self._session.execute(
      sqlalchemy.delete(RelationModel).where(
        sqlmodel.col(RelationModel.from_) == from_,
        sqlmodel.col(RelationModel.to_) == to_,
        sqlmodel.col(RelationModel.content).startswith(prefix, autoescape=True),
      )
    )

  async def aggregate(self, query: RelationAggregateQuery) -> tuple[RelationAggregate, ...]:
    return await aggregate_relations(self._session, query)

  async def find_json_field_many(
    self,
    content_prefix: str,
    field: str,
    values: typing.Collection[str],
    *,
    from_ids: typing.Collection[BlockID] | None = None,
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
    if from_ids is not None:
      statement = statement.where(sqlmodel.col(RelationModel.from_).in_(tuple(from_ids)))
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
      sqlmodel.col(RelationModel.from_).in_(tuple(block_ids))
    )
    if to_ids is not None:
      statement = statement.where(sqlmodel.col(RelationModel.to_).in_(tuple(to_ids)))
    if content is not None:
      statement = statement.where(RelationModel.content == content)
    if content_prefix is not None:
      statement = statement.where(
        sqlmodel.col(RelationModel.content).startswith(content_prefix, autoescape=True)
      )
    if lock:
      statement = statement.order_by(sqlmodel.col(RelationModel.id)).with_for_update()
    return tuple(await self._session.scalars(statement))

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
      .join(RelationModel, sqlmodel.col(RelationModel.to_) == sqlmodel.col(BlockModel.id))
      .where(
        sqlmodel.col(RelationModel.from_).in_(tuple(from_ids)),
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
    source = sqlmodel.col(RelationModel.from_)
    statement = (
      sqlalchemy.select(source, sqlalchemy.func.max(sqlmodel.col(BlockModel.updated_at)))
      .join(RelationModel, sqlmodel.col(RelationModel.to_) == sqlmodel.col(BlockModel.id))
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
    source = sqlmodel.col(RelationModel.from_)
    target = sqlmodel.col(RelationModel.to_)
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
      sqlmodel.select(sqlmodel.col(RelationModel.to_).label("id"))
      .where(RelationModel.from_ == from_id, RelationModel.content == membership)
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
      sqlmodel.col(RelationModel.from_).in_(member_ids),
      sqlmodel.col(RelationModel.to_).not_in(member_ids),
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
    endpoint: typing.Literal["from", "to"],
    contents: typing.Collection[str] = (),
    cursor: RelationID | None = None,
    limit: int = 21,
  ) -> tuple[RelationModel, ...]:
    """Read a bounded Relation page for one persisted endpoint direction."""
    if not block_ids or limit <= 0:
      return ()
    endpoint_column = RelationModel.from_ if endpoint == "from" else RelationModel.to_
    statement = sqlmodel.select(RelationModel).where(
      sqlmodel.col(endpoint_column).in_(tuple(block_ids))
    )
    if contents:
      statement = statement.where(sqlmodel.col(RelationModel.content).in_(tuple(contents)))
    relation_id_column = sqlmodel.col(RelationModel.id)
    if cursor is not None:
      statement = statement.where(relation_id_column < cursor)
    statement = statement.order_by(sqlmodel.desc(relation_id_column)).limit(limit)
    return tuple((await self._session.scalars(statement)).all())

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
    """Create if not exists, else return the existing one.

    Will NOT commit the session.
    """
    existing = (
      await self._session.scalars(
        sqlmodel.select(RelationModel).where(
          RelationModel.content == relation.content,
          RelationModel.from_ == relation.from_,
          RelationModel.to_ == relation.to_,
        )
      )
    ).one_or_none()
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
    """Get relations from/to a block

    :param include_in: Include the relations where the block is the target
    :param include_out: Include the relations where the block is the source
    :param content: If specified, filter relations by content (eq)
    """
    if not include_in and (not include_out):
      return ()
    directions: list[typing.Any] = []
    if include_in:
      directions.append(RelationModel.to_ == block_id)
    if include_out:
      directions.append(RelationModel.from_ == block_id)
    statement = sqlmodel.select(RelationModel).where(sqlalchemy.or_(*directions))
    if content is not None:
      statement = statement.where(RelationModel.content == content)
    res = (await self._session.scalars(statement)).all()
    return tuple(res)

  async def update(
    self,
    relation_id: RelationID,
    *,
    from_: BlockID | Undefined = _undefined,
    to_: BlockID | Undefined = _undefined,
    content: str | Undefined = _undefined,
  ) -> RelationModel:
    """Update selected relation facts in the surrounding transaction."""
    relation = (
      await self._session.scalars(
        sqlmodel.select(RelationModel).where(RelationModel.id == relation_id)
      )
    ).one_or_none()
    if relation is None:
      raise ValueError("Relation not found")
    if from_ is not _undefined:
      relation.from_ = typing.cast(BlockID, from_)
    if to_ is not _undefined:
      relation.to_ = typing.cast(BlockID, to_)
    if content is not _undefined:
      relation.content = typing.cast(str, content)
    await self._save_and_refresh(relation)
    return relation

  async def delete(self, relation_id: RelationID) -> bool:
    """Delete a relation, within the surrounding transaction."""
    relation = (
      await self._session.scalars(
        sqlmodel.select(RelationModel).where(RelationModel.id == relation_id)
      )
    ).one_or_none()
    if relation is None:
      return False
    await self._session.delete(relation)
    await self._session.flush()
    return True

  async def create(self, from_: BlockID, to_: BlockID, content: str) -> RelationModel:
    return (
      await self.create_many((RelationCreateForm(from_=from_, to_=to_, content=content),))
    )[0]

  async def random_incoming_sources(
    self, block_id: BlockID, content: str, limit: int
  ) -> tuple[BlockID, ...]:
    return tuple(
      await self._session.scalars(
        sqlmodel.select(RelationModel.from_)
        .where(RelationModel.to_ == block_id, RelationModel.content == content)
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
