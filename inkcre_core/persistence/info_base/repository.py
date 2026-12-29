from base64 import b64encode
from hashlib import sha256
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
import typing
from typing import Optional as Opt
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID, aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable
import sqlmodel

from inkcre_core.database_contract import INTERNAL_SCHEMA, PROTOCOL_SCHEMA
from inkcre_core.persistence.repository import (
  Repository,
  any_id,
  in_ids,
  in_text,
  locked_rows,
  text_array,
)
from inkcre_core.utils.types_ import Undefined, _undefined
from inkcre_core.schemas.info_base import row_id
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
from inkcre_core.utils.sql import find_by_json_field
from inkcre_core.persistence.info_base.aggregation import aggregate_relations
from inkcre_core.persistence.info_base.graph import (
  BLOCK_CONTENT,
  BLOCK_ID,
  BLOCK_RESOLVER,
  BLOCK_STORAGE,
  FROM_BLOCK,
  TO_BLOCK,
  RELATION_CONTENT,
  RELATION_ID,
  endpoints,
  endpoint_page,
  neighborhood_query,
  RelationEndpoint,
  BlockPosition,
  component_edges_query,
  incident_edges_query,
  incident_to,
)
from inkcre_core.persistence.info_base.filters import block_predicates, safe_jsonb
from inkcre_core.schemas.info_base.query import BlockQueryFilters, fits_postgres_integer
from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection


type _TextRanges = tuple[str, typing.Collection[tuple[str, str]]]

_PUBLICATION_HISTORY_LIMIT = 16
_PUBLICATION_SNAPSHOTS = sa.Table(
  "publication_snapshots",
  sa.MetaData(),
  sa.Column("source", sa.Integer),
  sa.Column("feed", sa.Text),
  sa.Column("scope", sa.Text),
  sa.Column("revision", sa.Text),
  sa.Column("members", JSONB),
  sa.Column("captured_at", sa.DateTime(timezone=True)),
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
    compact_digest = sa.func.encode(sa.func.decode(rows.c.digest, "hex"), "base64")
    return (
      sa.select(
        rows.c.collection_id,
        sa.func.jsonb_object_agg_unique(rows.c.address, compact_digest).label("members"),
      )
      .group_by(rows.c.collection_id)
      .subquery()
    )


def _publication_changes(current, previous):
  def entries(snapshot, alias):
    return sa.func.jsonb_each_text(snapshot).table_valued("key", "value").alias(alias)

  before = entries(previous, "previous_members")
  after = entries(current, "current_members")
  address = sa.func.coalesce(before.c.key, after.c.key)
  return (
    sa.select(address)
    .select_from(before.join(after, before.c.key == after.c.key, full=True))
    .where(before.c.value.is_distinct_from(after.c.value))
    .order_by(address)
  )


_BLOCK_JSON = safe_jsonb(BLOCK_CONTENT)


def _is_file_content(content):
  pointer = sa.func.jsonb_extract_path(content, "pointer")
  metadata = sa.func.jsonb_extract_path(content, "file_metadata")
  return sa.and_(
    BLOCK_STORAGE.is_not(None),
    sa.func.jsonb_typeof(pointer) == "string",
    sa.func.jsonb_typeof(metadata) == "object",
    content == sa.func.jsonb_build_object("pointer", pointer, "file_metadata", metadata),
  )


def _incoming_blocks(to_id: BlockID, content: str, resolvers: typing.Collection[str]):
  # Materialize source IDs once. Before ANALYZE catches up after a bulk import,
  # a join can otherwise rescan every incoming edge for every matching Block.
  sources = sa.select(FROM_BLOCK).where(TO_BLOCK == to_id, RELATION_CONTENT == content)
  ids = sa.func.array(sources.scalar_subquery(), type_=ARRAY(sa.Integer))
  return sa.select(BlockModel).where(
    BLOCK_ID == sa.any_(ids), in_text(BLOCK_RESOLVER, resolvers)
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
    sa.func.jsonb_to_record(_BLOCK_JSON)
    .table_valued(*(sa.column(key, JSONB) for key in names))
    .render_derived(with_types=True)
  )
  matches = matches.join(fields, sa.true())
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
  return sa.case(
    (
      sa.and_(
        in_text(BLOCK_RESOLVER, resolvers),
        BLOCK_STORAGE.is_(None),
      ),
      _BLOCK_JSON[field].astext,
    )
  )


def _sha256_text(value, encoding: typing.Literal["hex", "base64"] = "hex"):
  return sa.func.encode(sa.func.sha256(sa.func.convert_to(value, "UTF8")), encoding)


def _publication_block_digests(block_ids, projected_resolvers, ignored_content_keys):
  content = BLOCK_CONTENT
  json_content = _BLOCK_JSON
  projected = sa.case(
    (
      sa.and_(
        BLOCK_RESOLVER.in_(tuple(projected_resolvers)),
        BLOCK_STORAGE.is_(None),
        sa.func.jsonb_typeof(json_content) == "object",
      ),
      sa.cast(
        json_content.op("-")(
          sa.literal(list(ignored_content_keys), type_=ARRAY(sa.Text()))
        ),
        sa.Text,
      ),
    ),
    else_=content,
  )
  pointer_json = sa.case(
    (_is_file_content(json_content), safe_jsonb(json_content["pointer"].astext)),
    else_=json_content,
  )
  pointer = sa.case(
    (
      sqlmodel.col(StorageModel.type) == "postgresql_binary",
      pointer_json["blob_id"].astext,
    )
  )
  blob_id = sa.case(
    (
      sa.func.pg_input_is_valid(pointer, "uuid"),
      sa.cast(pointer, UUID),
    )
  )
  revision = sa.func.jsonb_build_array(
    BlockModel.id,
    BlockModel.resolver,
    BlockModel.storage,
    StorageModel.type,
    projected,
    sa.func.encode(sa.func.sha256(StorageBlobModel.data), "hex"),
  )
  return (
    sa.select(
      BLOCK_ID.label("id"),
      _sha256_text(sa.cast(revision, sa.Text)).label("digest"),
      sa.or_(
        BLOCK_STORAGE.is_(None),
        (sqlmodel.col(StorageModel.type) == "postgresql_binary").is_(True),
      ).label("snapshot_backed"),
    )
    .select_from(BlockModel)
    .outerjoin(StorageModel, sqlmodel.col(StorageModel.id) == BLOCK_STORAGE)
    .outerjoin(StorageBlobModel, sqlmodel.col(StorageBlobModel.id) == blob_id)
    .where(BLOCK_ID.in_(block_ids))
    .cte("publication_block_digests")
  )


def _publication_dependencies(
  collection_ids: typing.Collection[BlockID],
  membership: str,
  property_prefix: str,
  projected_resolvers: typing.Collection[str],
  ignored_content_keys: typing.Collection[str],
):
  requested = sa.select(
    sa.func.unnest(sa.literal(list(set(collection_ids)), type_=ARRAY(sa.Integer()))).label(
      "id"
    )
  ).cte("publication_collections")
  members = (
    sa.select(
      FROM_BLOCK.label("collection_id"),
      TO_BLOCK.label("block_id"),
      RELATION_ID.label("relation_id"),
    )
    .where(
      FROM_BLOCK.in_(sa.select(requested.c.id)),
      RELATION_CONTENT == membership,
    )
    .cte("publication_members")
  )
  properties = (
    sa.select(
      FROM_BLOCK.label("member_id"),
      TO_BLOCK.label("target_id"),
      RELATION_ID.label("relation_id"),
      RELATION_CONTENT.label("content"),
    )
    .where(
      FROM_BLOCK.in_(sa.select(members.c.block_id)),
      RELATION_CONTENT.startswith(property_prefix, autoescape=True),
    )
    .cte("publication_properties")
  )
  block_ids = sa.select(members.c.block_id).union(sa.select(properties.c.target_id))
  blocks = _publication_block_digests(block_ids, projected_resolvers, ignored_content_keys)
  edge = sa.func.jsonb_build_array(
    properties.c.member_id, properties.c.content, properties.c.target_id, blocks.c.digest
  )
  members_with_digests = sa.select(
    members.c.collection_id,
    members.c.block_id.label("member_id"),
    members.c.relation_id.label("membership_id"),
    sa.literal(0).label("kind"),
    members.c.relation_id,
    blocks.c.digest,
    blocks.c.snapshot_backed,
  ).join(blocks, blocks.c.id == members.c.block_id)
  properties_with_digests = (
    sa.select(
      members.c.collection_id,
      members.c.block_id.label("member_id"),
      members.c.relation_id.label("membership_id"),
      sa.literal(1).label("kind"),
      properties.c.relation_id,
      _sha256_text(sa.cast(edge, sa.Text)).label("digest"),
      blocks.c.snapshot_backed,
    )
    .join(properties, properties.c.member_id == members.c.block_id)
    .join(blocks, blocks.c.id == properties.c.target_id)
  )
  dependencies = members_with_digests.union_all(properties_with_digests).subquery()
  return requested, dependencies


def _aggregate_publication_digests(dependencies):
  return sa.func.string_agg(
    dependencies.c.digest,
    aggregate_order_by(sa.literal(""), dependencies.c.kind, dependencies.c.relation_id),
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
    sa.select(
      dependencies.c.collection_id,
      dependencies.c.member_id,
      _sha256_text(_aggregate_publication_digests(dependencies)).label("digest"),
      sa.func.bool_and(dependencies.c.snapshot_backed).label("snapshot_backed"),
    )
    .group_by(
      dependencies.c.collection_id, dependencies.c.member_id, dependencies.c.membership_id
    )
    .subquery()
  )
  return (
    sa.select(
      fingerprints.c.collection_id,
      _inline_json_text(*member_field).label("address"),
      fingerprints.c.digest,
      fingerprints.c.snapshot_backed,
      sqlmodel.col(BlockModel.updated_at),
    )
    .select_from(fingerprints)
    .join(BlockModel, BLOCK_ID == fingerprints.c.member_id)
    .subquery()
  )


def _matches_content(
  resolver: ResolverType, content: str | typing.Collection[str]
) -> sa.ColumnElement[bool]:
  match = (
    BLOCK_CONTENT == content
    if isinstance(content, str)
    else in_text(BLOCK_CONTENT, content)
  )
  return (BLOCK_RESOLVER == resolver) & match


def _has_outgoing(content: str, *, target: BlockID | None = None) -> sa.ColumnElement[bool]:
  statement = sqlmodel.select(RelationModel.id).where(
    FROM_BLOCK == BLOCK_ID, RELATION_CONTENT == content
  )
  if target is not None:
    statement = statement.where(TO_BLOCK == target)
  return sa.exists(statement)


_BLOCK_METADATA = sa.select(
  BLOCK_ID,
  BLOCK_RESOLVER,
  BLOCK_STORAGE,
  sqlmodel.col(BlockModel.created_at),
  sqlmodel.col(BlockModel.updated_at),
)


def _has_active_outgoing_prefix(prefix: str, *, target: BlockID) -> sa.ColumnElement[bool]:
  statement = sqlmodel.select(RelationModel.id).where(
    FROM_BLOCK == BLOCK_ID,
    TO_BLOCK == target,
    RELATION_CONTENT.startswith(prefix, autoescape=True),
    sqlmodel.col(RelationModel.updated_at) >= sqlmodel.col(BlockModel.updated_at),
  )
  return sa.exists(statement)


def _lookup_ids(ids: typing.Collection[int]) -> list[int]:
  """Unrepresentable IDs cannot match. Never discard inputs to locks or writes."""
  return list(filter(fits_postgres_integer, ids))


class _GraphRepository[Row: (BlockModel, RelationModel), Form: sqlmodel.SQLModel](
  Repository
):
  model: type[Row]
  form: type[Form]

  async def create_many(self, forms: Iterable[Form]) -> tuple[Row, ...]:
    """Insert only producer-owned fields and return rows in input order."""
    fields = set(self.form.model_fields)
    values = [item.model_dump(include=fields) for item in forms]
    if not values:
      return ()
    await self._session.flush()
    statement = sa.insert(self.model).returning(self.model, sort_by_parameter_order=True)
    return tuple(await self._session.scalars(statement, values))

  async def _rows(
    self, statement: sa.Select[tuple[Row]], *, lock: bool = False, ordered: bool = False
  ) -> tuple[Row, ...]:
    """All multi-row locks on one table take rows in identity order."""
    if lock or ordered:
      statement = statement.order_by(sqlmodel.col(self.model.id))
    if lock:
      statement = locked_rows(statement)
    return tuple(await self._session.scalars(statement))

  async def _by_ids(self, ids: typing.Collection[int], *, lock: bool) -> tuple[Row, ...]:
    if not lock:
      ids = _lookup_ids(ids)
    if not ids:
      return ()
    statement = sqlmodel.select(self.model).where(in_ids(sqlmodel.col(self.model.id), ids))
    return await self._rows(statement, lock=lock)

  async def get_many_indexed(
    self, ids: typing.Collection[int], *, lock: bool = False
  ) -> dict[int, Row]:
    """Return only saved rows, keyed by ID. Lock order is the same as get_many."""
    return {row_id(row): row for row in await self._by_ids(ids, lock=lock)}

  async def _patch(
    self,
    key: int,
    **fields: str | int | None | Undefined,
  ) -> Row:
    """Write only changes against the initial read. Return the database's whole row."""
    row = await self._session.get(self.model, key, populate_existing=True)
    if row is not None:
      changes = {
        name: value
        for name, value in fields.items()
        if value is not _undefined and value != getattr(row, name)
      }
      if not changes:
        return row
      row = await self._session.scalar(
        sa.update(self.model)
        .where(sqlmodel.col(self.model.id) == key)
        .values(**changes)
        .returning(self.model)
        .execution_options(populate_existing=True)
      )
    if row is None:
      raise ValueError(f"{self.model.__name__.removesuffix('Model')} not found")
    return row

  async def _delete_many(self, ids: typing.Collection[int]) -> None:
    if ids:
      match = in_ids(sqlmodel.col(self.model.id), ids)
      await self._session.execute(sa.delete(self.model).where(match))

  async def _delete(self, identity: int) -> bool:
    key = sqlmodel.col(self.model.id)
    statement = sa.delete(self.model).where(key == identity).returning(key)
    return await self._session.scalar(statement) is not None


class BlockRepository(_GraphRepository[BlockModel, BlockForm]):
  model = BlockModel
  form = BlockForm

  async def get_many(
    self, block_ids: typing.Collection[BlockID], *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    return await self._by_ids(block_ids, lock=lock)

  async def metadata(
    self, block_ids: typing.Collection[BlockID]
  ) -> dict[BlockID, BlockMetadata]:
    block_ids = _lookup_ids(block_ids)
    if not block_ids:
      return {}
    statement = _BLOCK_METADATA.where(in_ids(BLOCK_ID, block_ids))
    return {row.id: BlockMetadata(*row) for row in await self._session.execute(statement)}

  async def existing_ids(self, block_ids: typing.Collection[BlockID]) -> set[BlockID]:
    """Check membership without transferring Block contents."""
    block_ids = _lookup_ids(block_ids)
    if not block_ids:
      return set()
    statement = sqlmodel.select(BLOCK_ID).where(in_ids(BLOCK_ID, block_ids))
    return {value for value in await self._session.scalars(statement) if value is not None}

  async def without_outgoing_ids(
    self, block_ids: list[BlockID], content: str
  ) -> set[BlockID]:
    """Find requested sources without the given kind of edge."""
    statement = sa.select(BLOCK_ID).where(
      in_ids(BLOCK_ID, block_ids), ~_has_outgoing(content)
    )
    return {value for value in await self._session.scalars(statement) if value is not None}

  async def content_with_outgoing_ids(
    self, block_ids: list[BlockID], content: str
  ) -> dict[BlockID, tuple[ResolverType, str, tuple[BlockID | None, ...]]]:
    """Project the edges beside each source, preserving duplicate and null targets."""
    links = (
      sa.select(sa.func.array_agg(TO_BLOCK))
      .where(
        FROM_BLOCK == BlockModel.id,
        RELATION_CONTENT == content,
      )
      .scalar_subquery()
    )
    statement = sqlmodel.select(BLOCK_ID, BLOCK_RESOLVER, BlockModel.content, links).where(
      in_ids(BLOCK_ID, block_ids)
    )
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
      BLOCK_ID,
      limit=limit,
      after=after,
    )

  async def has_resolver_prefix(self, prefix: str) -> bool:
    statement = (
      sqlmodel.select(BlockModel.id)
      .where(BLOCK_RESOLVER.startswith(prefix, autoescape=True))
      .limit(1)
    )
    return await self._session.scalar(statement) is not None

  @staticmethod
  def _by_resolvers(
    resolvers: typing.Collection[str],
  ) -> sa.Select[tuple[BlockModel]]:
    return sqlmodel.select(BlockModel).where(in_text(BLOCK_RESOLVER, resolvers))

  async def get_by_resolvers(
    self, resolvers: typing.Collection[str], *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    if not resolvers:
      return ()
    statement = self._by_resolvers(resolvers)
    return await self._rows(statement, lock=lock)

  async def scan_by_resolvers(
    self, resolvers: typing.Collection[str], visit: typing.Callable[[BlockModel], None]
  ) -> None:
    """Visit matching blocks in one query. Finish the scan before issuing writes."""
    if resolvers:
      await self._scan(self._by_resolvers(resolvers), visit)

  async def get_by_file_origin(
    self, origin: str, *, lock: bool = False
  ) -> tuple[BlockModel, ...]:
    content = _BLOCK_JSON
    statement = sqlmodel.select(BlockModel).where(
      _is_file_content(content),
      sa.func.jsonb_extract_path_text(content, "file_metadata", "origin") == origin,
    )
    return tuple(
      block
      for block in await self._rows(statement, lock=lock)
      if (metadata := block.file_metadata) is not None and metadata.origin == origin
    )

  async def save_many(self, blocks: Iterable[BlockModel]) -> None:
    self._session.add_all(blocks)
    await self._session.flush()

  async def update_contents(self, updates: typing.Mapping[BlockID, str]) -> None:
    """Update only text, in ID order. A missing block aborts the transaction."""
    if updates:
      await self._session.execute(
        sa.update(BlockModel),
        [{"id": key, "content": updates[key]} for key in sorted(updates)],
      )

  async def replace_resolver(
    self, block_ids: typing.Collection[BlockID], old: ResolverType, new: ResolverType
  ) -> int:
    """Change only the expected resolver, without fetching or rewriting any content."""
    if not block_ids or old == new:
      return 0
    statement = (
      sa.update(BlockModel)
      .where(in_ids(BLOCK_ID, block_ids), BLOCK_RESOLVER == old)
      .values(resolver=new)
      .returning(BLOCK_ID)
    )
    return len((await self._session.scalars(statement)).all())

  async def get_random_many(self, count: int) -> tuple[BlockModel, ...]:
    """Return up to count distinct random Blocks."""
    if count <= 0:
      return ()
    # Sample identities in one snapshot. Sort only ids and ranks, not every payload.
    rank = sa.func.random().label("rank")
    sample = sa.select(BLOCK_ID, rank).order_by(rank).limit(count).subquery()
    statement = sqlmodel.select(BlockModel).join(sample, BLOCK_ID == sample.c.id)
    return await self._rows(statement.order_by(sample.c.rank))

  async def get_random(self) -> BlockModel | None:
    return next(iter(await self.get_random_many(1)), None)

  async def lock_resolver(self, block_id: BlockID) -> ResolverType | None:
    """Lock the block for update without retrieving its payload."""
    statement = sqlmodel.select(BlockModel.resolver).where(BLOCK_ID == block_id)
    return await self._one_or_none(statement, lock=True)

  async def get(self, block_id: BlockID, *, lock: bool = False) -> Opt[BlockModel]:
    if not lock and not fits_postgres_integer(block_id):
      return None
    statement = sqlmodel.select(BlockModel).where(BLOCK_ID == block_id)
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
    return await self._patch(
      block_id,
      content=_undefined if content is None else content,
      resolver=_undefined if resolver is None else resolver,
      storage=storage,
    )

  async def delete_many(self, block_ids: typing.Collection[BlockID]) -> None:
    await self._delete_many(block_ids)

  async def delete(self, block_id: BlockID) -> bool:
    return await self._delete(block_id)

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
      statement = statement.where(BLOCK_RESOLVER == resolver)
    return await self._rows(statement)

  async def create(self, form: BlockForm) -> BlockModel:
    return (await self.create_many((form,)))[0]

  async def find_content(self, resolver: str, content: str) -> BlockModel | None:
    statement = sqlmodel.select(BlockModel).where(_matches_content(resolver, content))
    return await self._one_or_none(statement, lock=False)

  async def matching_content(
    self, resolver: str, content: str | typing.Collection[str]
  ) -> tuple[BlockModel, ...]:
    statement = sqlmodel.select(BlockModel).where(_matches_content(resolver, content))
    return await self._rows(statement, ordered=True)

  async def matching_content_ids(
    self, resolver: ResolverType, content: str
  ) -> tuple[BlockID, ...]:
    statement = sqlmodel.select(BlockModel.id).where(_matches_content(resolver, content))
    return tuple(key for key in await self._session.scalars(statement) if key is not None)

  async def content_match_flags(
    self, block_ids: typing.Collection[BlockID], resolver: ResolverType, content: str
  ) -> dict[BlockID, bool]:
    """Keep non-matching blocks distinguishable from missing ones."""
    statement = sa.select(BLOCK_ID, _matches_content(resolver, content)).where(
      in_ids(BLOCK_ID, block_ids)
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
    lock: bool = False,
  ) -> tuple[BlockModel, ...]:
    statement = sqlmodel.select(BlockModel).where(
      BLOCK_RESOLVER == resolver,
      find_by_json_field(BLOCK_CONTENT, field, value),
    )
    if block_ids is not None:
      statement = statement.where(in_ids(BLOCK_ID, block_ids))
    return await self._rows(statement, lock=lock)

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
      value = sa.func.lower(value)
      values = tuple(item.lower() for item in values)
      if prefix is not None:
        prefix = prefix.lower()
    matches: list[sa.ColumnElement[bool]] = [in_text(value, values)] if values else []
    if prefix is not None:
      matches.append(value.startswith(prefix, autoescape=True))
    statement = self._by_resolvers(resolvers).where(sa.or_(*matches))
    return await self._rows(statement, ordered=True, lock=lock)

  async def acquire_transaction_lock(
    self, namespace: str | typing.Collection[str], *, shared: bool = False
  ) -> None:
    """Lock transaction keys in a consistent order, even across reversed batches."""
    lock = sa.func.pg_advisory_xact_lock_shared if shared else sa.func.pg_advisory_xact_lock
    if isinstance(namespace, str):
      await self._session.execute(sa.select(lock(sa.func.hashtextextended(namespace, 0))))
    elif namespace:
      items = sa.func.unnest(text_array(namespace)).table_valued("name").render_derived()
      key = sa.func.hashtextextended(items.c.name, 0)
      await self._session.execute(sa.select(lock(key)).order_by(key))

  async def get_related(
    self, block_id: BlockID, *, content: str, outgoing: bool = True
  ) -> BlockModel | None:
    endpoint, other = endpoints(outgoing=outgoing)
    statement = (
      sqlmodel.select(BlockModel)
      .join(RelationModel, BLOCK_ID == other)
      .where(
        endpoint == block_id,
        RELATION_CONTENT == content,
      )
      .limit(1)
    )
    return (await self._session.scalars(statement)).first()

  @staticmethod
  def _incoming(
    to_id: BlockID,
    content: str,
    resolvers: typing.Collection[str],
    json_ranges: _TextRanges | None,
  ) -> sa.Select[tuple[BlockModel]] | None:
    """Match a named edge and optionally one of the inclusive JSON field ranges."""
    statement = _incoming_blocks(to_id, content, resolvers).order_by(BLOCK_ID)
    if json_ranges is not None:
      field, ranges = json_ranges
      if not ranges:
        return None
      value = _inline_json_text(resolvers, field).collate("C")
      statement = statement.where(
        sa.or_(*(sa.and_(value >= first, value <= last) for first, last in ranges))
      )
    return statement

  async def get_incoming_blocks(
    self,
    to_id: BlockID,
    content: str,
    *,
    resolvers: typing.Collection[str],
    json_ranges: _TextRanges | None = None,
  ) -> tuple[BlockModel, ...]:
    statement = self._incoming(to_id, content, resolvers, json_ranges)
    return await self._rows(statement) if statement is not None else ()

  async def get_incoming_contents(
    self,
    to_id: BlockID,
    content: str,
    *,
    resolvers: typing.Collection[str],
    json_ranges: _TextRanges | None = None,
  ) -> typing.Sequence[tuple[BlockID, ResolverType, str]]:
    """Return stored text in block order without putting every row in the session."""
    statement = self._incoming(to_id, content, resolvers, json_ranges)
    if statement is None:
      return ()
    query = statement.with_only_columns(
      sa.type_coerce(BLOCK_ID, sa.Integer), BLOCK_RESOLVER, BLOCK_CONTENT
    )
    return (await self._session.execute(query)).tuples().all()

  @staticmethod
  def _with_outgoing(content_prefix: str):
    return (
      sqlmodel.select(BlockModel, RelationModel)
      .outerjoin(
        RelationModel,
        sa.and_(
          FROM_BLOCK == BLOCK_ID,
          RELATION_CONTENT.startswith(content_prefix, autoescape=True),
        ),
      )
      .order_by(BLOCK_ID, RELATION_ID)
    )

  async def content_with_targets(
    self, block_ids: typing.Collection[BlockID], content_prefix: str
  ) -> dict[BlockID, tuple[str, dict[str, list[BlockID]]]]:
    """Keep each source's stored text, even when it has no matching target."""
    ids = _lookup_ids(block_ids)
    if not ids:
      return {}
    query = self._with_outgoing(content_prefix).where(in_ids(BLOCK_ID, ids))
    rows = query.with_only_columns(BLOCK_ID, BLOCK_CONTENT, RELATION_CONTENT, TO_BLOCK)
    found: dict[int, tuple[str, dict[str, list[int]]]] = {}
    for key, text, label, target in await self._session.execute(rows):
      _, links = found.setdefault(key, (text, {}))
      if target is not None:
        links.setdefault(label, []).append(target)
    return found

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
    identity = BLOCK_ID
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
    identity = BLOCK_ID
    # Share only sort keys and IDs between the count and page. Fetch full
    # Block content after LIMIT and preserve the count if the page is empty.
    keys = []
    for key, kind in order_by:
      value = fields[key][()].astext
      keys.append(
        value.collate("C")
        if kind == "text"
        else sa.func.coalesce(sa.cast(value, sa.Numeric), 0)
      )
    candidates = matches.with_only_columns(*keys, identity).cte("candidates")
    count = sa.select(sa.func.count().label("total")).select_from(candidates).subquery()
    page = (
      sa.select(candidates)
      .order_by(*candidates.c)
      # The API accepts arbitrarily large past-end offsets. PostgreSQL uses int8.
      .offset(min(offset, 2**63 - 1))
      .limit(limit)
      .subquery()
    )
    statement = (
      sa.select(BlockModel, count.c.total)
      .select_from(count)
      .outerjoin(page, sa.true())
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
    related = sqlmodel.select(FROM_BLOCK).where(in_ids(TO_BLOCK, to_ids))
    statement = sqlmodel.select(BlockModel).where(
      BLOCK_ID.in_(related), in_text(BLOCK_RESOLVER, resolvers)
    )
    if before is not None:
      statement = statement.where(BLOCK_ID < before)
    statement = statement.order_by(BLOCK_ID.desc()).limit(limit)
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
    selections = [
      sa.select(BLOCK_ID)
      .join(RelationModel, BLOCK_ID == FROM_BLOCK)
      .where(
        in_ids(TO_BLOCK, targets),
        RELATION_CONTENT == label,
        in_text(BLOCK_RESOLVER, resolvers),
      )
      for targets, label, resolvers in members
      if targets
    ]
    if block_ids:
      selections.append(sa.select(BLOCK_ID).where(in_ids(BLOCK_ID, block_ids)))
    if not selections:
      return ()
    selection = selections[0] if len(selections) == 1 else sa.union(*selections)
    statement = self._with_outgoing(content_prefix).where(BLOCK_ID.in_(selection))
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
      BLOCK_RESOLVER.not_in(tuple(exclude_resolvers))
    )
    statement = (
      statement.order_by(sa.func.random())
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
    sources = sqlmodel.select(RelationModel.from_block_id).where(
      TO_BLOCK == target, RELATION_CONTENT == content
    )
    matches = (BLOCK_RESOLVER == resolver, BLOCK_ID.in_(sources))
    total = await self._session.scalar(
      sqlmodel.select(sa.func.count(BLOCK_ID)).where(*matches)
    )
    statement = sqlmodel.select(BlockModel).where(*matches).order_by(BLOCK_ID.desc())
    if before is not None:
      statement = statement.where(BLOCK_ID < before)
    return await self._rows(statement.limit(limit)), total or 0

  async def indexed_page_candidates(
    self,
    resolver: ResolverType,
    exclude_outgoing: str,
    order: sa.ColumnElement[str],
    *,
    bounds: tuple[str, tuple[str, BlockID]],
    limit: int,
  ) -> tuple[BlockModel, ...]:
    """Seek indexed rows and keep every unclassified row for the original decoder."""
    lower, before = bounds
    # A generic prepared plan must still see the partial index predicate.
    roots = sa.select(BLOCK_ID).where(
      BLOCK_RESOLVER == sa.literal(resolver, literal_execute=True),
      ~_has_outgoing(exclude_outgoing),
    )
    page = (
      roots.where(order >= lower, sa.tuple_(order, BLOCK_ID) < before)
      .order_by(order.desc(), BLOCK_ID.desc())
      .limit(limit)
    )
    candidates = roots.where(order.is_(None)).union_all(page)
    statement = (
      sqlmodel.select(BlockModel).where(BLOCK_ID.in_(candidates)).order_by(BLOCK_ID)
    )
    return await self._rows(statement)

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
    statement = self._by_resolvers(resolvers).where(~_has_outgoing(content))
    if exclude_outgoing_prefix_to is not None:
      prefix, target = exclude_outgoing_prefix_to
      statement = statement.where(~_has_active_outgoing_prefix(prefix, target=target))
    if after_block is not None:
      statement = statement.where(BLOCK_ID > after_block)
    if prefer_outgoing_to is not None:
      relation, target = prefer_outgoing_to
      statement = statement.order_by(_has_outgoing(relation, target=target).desc())
    statement = statement.order_by(BLOCK_ID).limit(limit)
    return await self._rows(statement)


def _accept_legacy_endpoints[**P](
  write: Callable[P, Awaitable[RelationModel]],
) -> Callable[P, typing.Coroutine[object, object, RelationModel]]:
  """Keep the typed SDK signature while accepting legacy extension calls."""

  @wraps(write)
  async def invoke(*args: P.args, **kwargs: P.kwargs) -> RelationModel:
    normalize_relation_keywords(kwargs)
    return await write(*args, **kwargs)

  return invoke


class RelationRepository(_GraphRepository[RelationModel, RelationCreateForm]):
  model = RelationModel
  form = RelationCreateForm

  def __init__(
    self,
    session: AsyncSession,
    write_publication: Callable[[Executable], Awaitable[bool]] | None = None,
  ) -> None:
    super().__init__(session)
    self._publication_writer = write_publication

  async def get_many(
    self, relation_ids: typing.Collection[RelationID]
  ) -> tuple[RelationModel, ...]:
    return await self._by_ids(relation_ids, lock=False)

  async def metadata(
    self, relation_ids: typing.Collection[RelationID]
  ) -> dict[RelationID, RelationMetadata]:
    relation_ids = _lookup_ids(relation_ids)
    if not relation_ids:
      return {}
    statement = sa.select(
      RELATION_ID,
      FROM_BLOCK,
      TO_BLOCK,
      sqlmodel.col(RelationModel.updated_at),
    ).where(in_ids(RELATION_ID, relation_ids))
    return {
      row.id: RelationMetadata(*row) for row in await self._session.execute(statement)
    }

  @staticmethod
  def _for_endpoints(
    block_ids: typing.Collection[BlockID],
    contents: typing.Collection[str] | None,
    endpoint: RelationEndpoint = "both",
  ) -> sa.Select[tuple[RelationModel]]:
    # One array is shared by both directions of an unordered scan.
    statement = sqlmodel.select(RelationModel).where(
      incident_to(any_id(block_ids), incoming=endpoint != "from", outgoing=endpoint != "to")
    )
    if contents is not None:
      statement = statement.where(in_text(RELATION_CONTENT, contents))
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
    return await self._rows(statement)

  async def scan_for_endpoints(
    self,
    block_ids: typing.Collection[BlockID],
    *,
    visit: typing.Callable[[RelationModel], None],
    contents: typing.Collection[str] | None = None,
    endpoint: RelationEndpoint = "both",
  ) -> None:
    """Visit each matching edge once, even when both endpoints are selected."""
    if block_ids and (contents is None or contents):
      await self._scan(self._for_endpoints(block_ids, contents, endpoint), visit)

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
    query = incident_edges_query(direction)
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
    await self._delete_many(relation_ids)

  async def has_directed_path(self, start: BlockID, target: BlockID, content: str) -> bool:
    """Check exact-content reachability without loading edges or materializing paths."""
    reached = sa.select(sa.literal(start).label("node")).cte(recursive=True)
    following = (
      sa.select(TO_BLOCK)
      .join(reached, FROM_BLOCK == reached.c.node)
      .where(RELATION_CONTENT == content)
    )
    # UNION on the node ID alone visits each node once, even in cyclic data.
    reached = reached.union(following)
    match = sa.select(reached.c.node).where(reached.c.node == target).exists()
    return bool(await self._session.scalar(sa.select(match)))

  async def exclusive_tree(
    self, root: BlockID, resolver: ResolverType, parent: str, target_prefix: str
  ) -> tuple[tuple[BlockID, ...], set[BlockID]]:
    """Breadth-first nodes and their exclusive targets, in one statement snapshot."""
    # With one parent per child, a reachable cycle must pass through the root.
    # OFFSET 1 tests for a second claim, including a duplicate from the same owner.
    statement = sa.text(f"""
      WITH RECURSIVE tree(id, depth) AS (
        SELECT CAST(:root AS integer), 0
        UNION ALL
        SELECT b.id, t.depth + 1
          FROM tree t
          JOIN {PROTOCOL_SCHEMA}.relations r ON r.to_ = t.id AND r.content = :parent
          JOIN {PROTOCOL_SCHEMA}.blocks b ON b.id = r.from_
         WHERE b.id <> :root AND b.resolver = :resolver
           AND NOT EXISTS (
             SELECT FROM {PROTOCOL_SCHEMA}.relations
              WHERE from_ = b.id AND content = :parent OFFSET 1
           )
      )
      SELECT array_agg(t.id ORDER BY t.id), array_remove(array_agg(a.to_), NULL)
        FROM tree t LEFT JOIN {PROTOCOL_SCHEMA}.relations a
          ON a.from_ = t.id AND starts_with(a.content, :prefix)
         AND NOT EXISTS (
           SELECT FROM {PROTOCOL_SCHEMA}.relations
            WHERE to_ = a.to_ AND starts_with(content, :prefix) OFFSET 1
         )
       GROUP BY t.depth ORDER BY t.depth
    """)
    params = dict(root=root, resolver=resolver, parent=parent, prefix=target_prefix)
    levels = (await self._session.execute(statement, params)).all()
    return (
      tuple(node for nodes, _ in levels for node in set(nodes)),
      {key for _, targets in levels for key in targets},
    )

  async def missing_targets(self, source: BlockID, contents: set[str]) -> set[str]:
    """A relation with a null target does not supply content."""
    links = sqlmodel.select(RelationModel.content).where(
      FROM_BLOCK == source,
      TO_BLOCK.is_not(None),
      in_text(RELATION_CONTENT, contents),
    )
    return contents.difference(await self._session.scalars(links))

  async def delete_outgoing_prefix(
    self, from_block_id: BlockID, to_block_id: BlockID, prefix: str
  ) -> None:
    await self._session.execute(
      sa.delete(RelationModel).where(
        FROM_BLOCK == from_block_id,
        TO_BLOCK == to_block_id,
        RELATION_CONTENT.startswith(prefix, autoescape=True),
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
    statement = (
      sqlmodel.select(RelationModel)
      .where(
        RELATION_CONTENT.startswith(content_prefix, autoescape=True),
        in_text(safe_jsonb(RELATION_CONTENT)[field].astext, values),
      )
      .order_by(RELATION_ID)
    )
    return await self._rows(statement)

  async def outgoing_targets(
    self, block_ids: typing.Collection[BlockID], *contents: str
  ) -> dict[str, dict[BlockID, list[BlockID]]]:
    """Preserve parallel edges in ID order for each edge name and source."""
    result: dict[str, dict[int, list[int]]] = {name: {} for name in contents}
    ids = _lookup_ids(block_ids)
    if ids and contents:
      edges = self._for_endpoints(ids, contents, "from").with_only_columns(
        RELATION_CONTENT, FROM_BLOCK, TO_BLOCK
      )
      for name, source, target in await self._session.execute(
        edges.where(TO_BLOCK.is_not(None)).order_by(RELATION_ID)
      ):
        result[name].setdefault(source, []).append(target)
    return result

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
    statement = self._for_endpoints(
      block_ids, None if content is None else (content,), endpoint="from"
    )
    if to_ids is not None:
      statement = statement.where(in_ids(TO_BLOCK, to_ids))
    if content_prefix is not None:
      statement = statement.where(
        RELATION_CONTENT.startswith(content_prefix, autoescape=True)
      )
    return await self._rows(statement, lock=lock)

  async def outgoing_integer_candidates(
    self, source: BlockID, field: str, ranges: tuple[tuple[int, int], ...]
  ) -> tuple[RelationModel, ...]:
    """Exclude other integers, leaving ambiguous JSON for the caller's exact check."""
    key = safe_jsonb(RELATION_CONTENT)[field].astext
    if len(ranges) == 1 and ranges[0][0] == ranges[0][1]:
      other = sa.func.nullif(key, str(ranges[0][0]))
      match = sa.func.pg_input_is_valid(other, "bigint").is_not(True)
    else:
      numbers = sa.literal(
        [pg.Range(lo, hi, bounds="[]") for lo, hi in ranges], type_=pg.INT8MULTIRANGE()
      )
      valid = sa.func.pg_input_is_valid(key, "bigint")
      match = sa.case((valid, numbers.contains(sa.cast(key, sa.BigInteger))), else_=True)
    return await self._rows(
      sqlmodel.select(RelationModel).where(FROM_BLOCK == source, match)
    )

  @staticmethod
  def content_revision(content: str) -> str:
    """Opaque version of the stored text, for use with related_blocks."""
    return b64encode(sha256(content.encode()).digest()).decode("ascii")

  async def related_blocks(
    self,
    block_id: BlockID,
    content: str,
    *,
    outgoing: bool = True,
    exclude_revisions: tuple[ResolverType, typing.Collection[str]] | None = None,
  ) -> tuple[tuple[RelationID, BlockModel | None], ...]:
    """Preserve duplicates and missing endpoints, skipping known revisions by resolver."""
    endpoint, other = endpoints(outgoing=outgoing)
    statement = (
      sqlmodel.select(RelationModel.id, BlockModel)
      .select_from(RelationModel)
      .outerjoin(BlockModel, BLOCK_ID == other)
      .where(endpoint == block_id, RELATION_CONTENT == content)
    )
    if exclude_revisions is not None and exclude_revisions[1]:
      resolver, digests = exclude_revisions
      known = sa.select(sa.func.unnest(text_array(digests)))
      # A missing endpoint or a changed resolver still needs the caller's attention.
      revision = _sha256_text(BLOCK_CONTENT, "base64")
      statement = statement.where(
        ((BLOCK_RESOLVER == resolver) & revision.in_(known)).is_not(True)
      )
    return tuple((key, block) for key, block in await self._session.execute(statement))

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
    statement = sa.select(BLOCK_ID).where(
      in_ids(BLOCK_ID, ids),
      _matches_content(resolver, content),
      _has_outgoing(relation, target=target),
    )
    return {key for key in await self._session.scalars(statement) if key is not None}

  async def incoming_links(
    self, target: BlockID, *, resolver: ResolverType
  ) -> tuple[tuple[str, BlockModel], ...]:
    """Return each incoming relation's content with its matching source Block."""
    statement = (
      sqlmodel.select(RelationModel.content, BlockModel)
      .select_from(RelationModel)
      .join(BlockModel, BLOCK_ID == FROM_BLOCK)
      .where(TO_BLOCK == target, BLOCK_RESOLVER == resolver)
      .order_by(RELATION_ID)
    )
    return tuple(
      (content, block) for content, block in await self._session.execute(statement)
    )

  async def named_targets(
    self, source: BlockID, names: tuple[str, ...], *, cursor: RelationID | None, limit: int
  ) -> tuple[tuple[RelationModel, BlockModel], ...]:
    """Page non-self targets by newest edge, matching ASCII case independently of locale."""
    statement = (
      sqlmodel.select(RelationModel, BlockModel)
      .join(BlockModel, TO_BLOCK == BLOCK_ID)
      .where(
        FROM_BLOCK == source,
        TO_BLOCK != source,
        in_text(sa.func.lower(RELATION_CONTENT.collate("C")), names),
      )
      .order_by(RELATION_ID.desc())
      .limit(limit)
    )
    if cursor is not None:
      statement = statement.where(RELATION_ID < cursor)
    return tuple((edge, target) for edge, target in await self._session.execute(statement))

  async def get_outgoing_blocks(
    self,
    from_ids: typing.Collection[BlockID],
    content: str,
    *other_contents: str,
    target_field: tuple[typing.Collection[str], str, typing.Collection[str]] | None = None,
    lock: bool = False,
    include_prefixed: bool = False,
  ) -> tuple[tuple[RelationModel, BlockModel], ...]:
    """Read the requested relations and their targets in one snapshot."""
    if not from_ids:
      return ()
    names = (content, *other_contents)
    matches = in_text(RELATION_CONTENT, names)
    if include_prefixed:
      # PostgreSQL ^@ matches literal prefixes, including %, _ and the escape character.
      matches = matches | RELATION_CONTENT.bool_op("^@")(
        sa.any_(text_array(f"{name}:" for name in names))
      )
    statement = (
      sqlmodel.select(BlockModel, RelationModel)
      .join(RelationModel, TO_BLOCK == BLOCK_ID)
      .where(in_ids(FROM_BLOCK, from_ids), matches)
    )
    if target_field is not None:
      resolvers, field, values = target_field
      statement = statement.where(in_text(_inline_json_text(resolvers, field), values))
    if lock:
      statement = locked_rows(statement.order_by(BLOCK_ID, RELATION_ID))
    return tuple((link, block) for block, link in await self._session.execute(statement))

  async def max_outgoing_block_updates(
    self, from_ids: typing.Collection[BlockID], content: str
  ) -> dict[BlockID, datetime]:
    """Return the latest target update per source without loading target bodies."""
    statement = (
      sa.select(FROM_BLOCK, sa.func.max(sqlmodel.col(BlockModel.updated_at)))
      .join(
        RelationModel,
        TO_BLOCK == BLOCK_ID,
      )
      .select_from(BlockModel)
      .where(in_ids(FROM_BLOCK, from_ids), RELATION_CONTENT == content)
      .group_by(FROM_BLOCK)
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
      sa.select(
        dependencies.c.collection_id,
        _aggregate_publication_digests(dependencies).label("hashes"),
      )
      .group_by(dependencies.c.collection_id)
      .subquery()
    )
    statement = sa.select(
      requested.c.id,
      _sha256_text(sa.func.coalesce(fingerprints.c.hashes, "")),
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
    statement = sa.select(members.c.address, members.c.digest)
    return tuple(
      (address, bytes.fromhex(digest))
      for address, digest in await self._session.execute(statement)
    )

  async def retained_publications(
    self, feed: str, revisions: dict[BlockID, PublicationRevision]
  ) -> set[BlockID]:
    snapshots = _PUBLICATION_SNAPSHOTS
    statement = sa.select(snapshots.c.source).where(
      snapshots.c.feed == feed,
      sa.tuple_(snapshots.c.source, snapshots.c.scope, snapshots.c.revision).in_(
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
    requested = sa.values(
      sa.column("source", sa.Integer),
      sa.column("scope", sa.Text),
      sa.column("revision", sa.Text),
      name="requested_publications",
    ).data(sorted(_publication_keys(revisions)))
    members = feed._members(revisions.keys())
    rows = sa.select(
      requested.c.source,
      sa.literal(feed.name),
      requested.c.scope,
      requested.c.revision,
      sa.func.coalesce(members.c.members, sa.literal({}, type_=JSONB)),
    ).outerjoin(members, members.c.collection_id == requested.c.source)
    insert = pg_insert(_PUBLICATION_SNAPSHOTS).from_select(
      ("source", "feed", "scope", "revision", "members"), rows
    )
    return await self._write_publication(insert.on_conflict_do_nothing())

  async def _prune_publications(
    self, feed: str, revisions: dict[BlockID, PublicationRevision]
  ) -> None:
    snapshots = _PUBLICATION_SNAPSHOTS
    key = sa.tuple_(snapshots.c.source, snapshots.c.scope, snapshots.c.revision)
    ranked = (
      sa.select(
        snapshots.c.source,
        snapshots.c.scope,
        snapshots.c.revision,
        sa.func.row_number()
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
    expired = sa.select(ranked.c.source, ranked.c.scope, ranked.c.revision).where(
      ranked.c.position >= _PUBLICATION_HISTORY_LIMIT
    )
    await self._write_publication(
      sa.delete(snapshots).where(snapshots.c.feed == feed, key.in_(expired))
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
        sa.select(snapshots.c.revision).where(*scope, snapshots.c.revision.in_(requested))
      )
    )
    if (
      previous_revision and previous_revision != revision and previous_revision not in known
    ):
      raise ValueError("Unknown publication revision")

    def members_at(key: str):
      return (
        sa.select(snapshots.c.members)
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
        current = sa.func.coalesce(
          sa.select(live.c.members).scalar_subquery(),
          sa.literal({}, type_=JSONB),
        )
    changed = ()
    if previous_revision != revision:
      previous = (
        members_at(previous_revision) if previous_revision else sa.literal({}, type_=JSONB)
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
    has_properties = (
      sa.select(RELATION_ID)
      .where(
        FROM_BLOCK == BLOCK_ID,
        RELATION_CONTENT.startswith(feed.property_prefix, autoescape=True),
      )
      .correlate(BlockModel)
      .exists()
    )
    address = _inline_json_text(*feed.member_field)
    value = _inline_json_text((resolver,), field)
    statement = (
      sa.select(address, value)
      .select_from(RelationModel)
      .join(BlockModel, BLOCK_ID == TO_BLOCK)
      .where(
        FROM_BLOCK == collection_id,
        RELATION_CONTENT == feed.membership,
        ~has_properties,
        BLOCK_RESOLVER == resolver,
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
    statement = sa.select(
      members.c.address,
      members.c.updated_at,
      sa.case((members.c.snapshot_backed, members.c.digest)),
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
      sqlmodel.select(TO_BLOCK.label("id"))
      .where(FROM_BLOCK == from_id, RELATION_CONTENT == membership)
      .cte("members")
    )
    member_ids = sa.select(members.c.id)
    legacy = sqlmodel.select(BlockModel.id).where(
      BLOCK_ID.in_(member_ids),
      BLOCK_RESOLVER.in_(tuple(legacy_resolvers)),
    )
    payload = sa.case(
      (
        RELATION_CONTENT.startswith(link_prefix, autoescape=True),
        sa.func.substr(RELATION_CONTENT, len(link_prefix) + 1),
      )
    )
    field, value = link_match
    external = sqlmodel.select(RelationModel.id).where(
      FROM_BLOCK.in_(member_ids),
      TO_BLOCK.not_in(member_ids),
      sa.cast(payload, JSONB)[field].astext == value,
    )
    return bool(
      await self._session.scalar(sa.select(sa.or_(legacy.exists(), external.exists())))
    )

  async def save(self, relation: RelationModel) -> None:
    self._session.add(relation)
    await self._session.flush()

  async def remove(self, relation: RelationModel) -> None:
    await self._session.delete(relation)

  async def get_by_id(self, relation_id: RelationID) -> RelationModel | None:
    if not fits_postgres_integer(relation_id):
      return None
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
    block_ids = _lookup_ids(block_ids)
    if not block_ids or limit <= 0:
      return ()
    page = endpoint_page(
      lambda col: in_ids(col, block_ids),
      endpoint,
      in_text(RELATION_CONTENT, contents) if contents else None,
      cursor,
      limit,
    )
    return tuple(await self._session.scalars(sa.select(RelationModel).from_statement(page)))

  async def get_endpoint_pages(
    self,
    positions: typing.Iterable[BlockPosition],
    *,
    endpoint: RelationEndpoint,
    contents: typing.Collection[str],
    limit: int,
  ) -> dict[BlockPosition, list[RelationModel]]:
    """Separate pages, including empty pages and different cursors on the same block."""
    pages: dict[BlockPosition, list[RelationModel]] = {key: [] for key in positions}
    if selected := [key for key in pages if fits_postgres_integer(key[0])]:
      ids, cursors = zip(*selected, strict=True)
      query = neighborhood_query(endpoint)
      args = {
        "block_ids": ids,
        "cursors": cursors,
        "contents": tuple(contents) or None,
        "edge_limit": limit,
      }
      for block, before, row in await self._session.execute(query, args):
        pages[block, before].append(row)
    return pages

  @staticmethod
  def _exact(
    source: BlockID, target: BlockID, content: str
  ) -> sa.Select[tuple[RelationModel]]:
    return sqlmodel.select(RelationModel).where(
      FROM_BLOCK == source,
      TO_BLOCK == target,
      RELATION_CONTENT == content,
    )

  async def exists(self, source: BlockID, target: BlockID, content: str) -> bool:
    match = self._exact(source, target, content).exists()
    return bool(await self._session.scalar(sa.select(match)))

  async def get_path_neighbors(
    self,
    block_ids: typing.Sequence[BlockID],
    *,
    endpoint: typing.Literal["from", "to"],
    contents: typing.Collection[str],
    limit: int,
  ) -> tuple[RelationModel, ...]:
    """Keep the newest matching proof per neighbor across an equal-depth frontier."""
    current, neighbor = endpoints(outgoing=endpoint == "from")
    proofs = sa.select(sa.func.max(RELATION_ID)).where(
      in_ids(current, _lookup_ids(block_ids)), neighbor.is_not(None)
    )
    if contents:
      proofs = proofs.where(in_text(RELATION_CONTENT, contents))
    ids = proofs.group_by(neighbor).order_by(neighbor).limit(limit)
    return await self._rows(
      sa.select(RelationModel).where(RELATION_ID.in_(ids)).order_by(RELATION_ID.desc())
    )

  async def get_component_edges(
    self,
    block_ids: typing.Sequence[BlockID],
    *,
    contents: tuple[str, ...],
    limit: int,
  ) -> list[tuple[BlockID, RelationModel]]:
    """Visit each Block's outgoing then incoming Relations, newest first per side."""
    if not contents or not block_ids:
      return []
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
    await self.save(relation)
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
    statement = sqlmodel.select(RelationModel).where(
      incident_to(block_id, incoming=include_in, outgoing=include_out)
    )
    if content is not None:
      statement = statement.where(RELATION_CONTENT == content)
    return await self._rows(statement)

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
    return await self._patch(
      relation_id,
      from_block_id=from_block_id,
      to_block_id=to_block_id,
      content=content,
    )

  async def delete(self, relation_id: RelationID) -> bool:
    return await self._delete(relation_id)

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
        .where(TO_BLOCK == block_id, RELATION_CONTENT == content)
        .order_by(sa.func.random())
        .limit(limit)
      )
    )

  async def recent(
    self,
    limit: int,
    *,
    contents: typing.Collection[str] = (),
    exclude_resolvers: typing.Collection[str] = (),
  ) -> tuple[RelationModel, ...]:
    statement = (
      sqlmodel.select(RelationModel)
      .order_by(sqlmodel.desc(RelationModel.updated_at), sqlmodel.desc(RelationModel.id))
      .limit(limit)
    )
    if contents:
      statement = statement.where(in_text(RELATION_CONTENT, contents))
    if exclude_resolvers:
      excluded = sa.select(BLOCK_ID).where(in_text(BLOCK_RESOLVER, exclude_resolvers))
      statement = statement.where(FROM_BLOCK.not_in(excluded), TO_BLOCK.not_in(excluded))
    return await self._rows(statement)
