from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
import json
import typing

import pydantic

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base import BlockForm, BlockModel, RelationCreateForm, row_id

from .archive_merge import add_capture, merge_archive_record
from .model import (
  TextPolicy,
  TwitterBatch,
  TwitterIdentity,
  TwitterMedia,
  TwitterPost,
  TwitterRecord,
  TwitterUser,
)


POST_RESOLVER = "extensions.twitter.tweet.v2"
USER_RESOLVER = "extensions.twitter.user.v1"
MEDIA_RESOLVER = "extensions.twitter.media.v1"
LEGACY_POST_RESOLVER = "extensions.twitter.tweet.v1"
REFERENCE_SCHEMA = "extensions.twitter.reference.v1"
TWITTER_WRITE_LOCK = "extensions.twitter.reconcile"


class ArchiveKind[Entity: TwitterRecord]:
  """Each graph key names a full entity or a reference containing its ID alone."""

  def __init__(self, resolver: str, model: type[Entity]) -> None:
    self.resolver = resolver
    self.model = model
    self.stored = pydantic.TypeAdapter[Entity | TwitterIdentity](
      typing.Annotated[model | TwitterIdentity, pydantic.Field(union_mode="left_to_right")]
    )

  def decode(self, raw: str | bytes) -> Entity | TwitterIdentity:
    # External storage can supply UTF-16 or UTF-8 with a byte order mark.
    return self.stored.validate_python(json.loads(raw))


USER = ArchiveKind(USER_RESOLVER, TwitterUser)
POST = ArchiveKind(POST_RESOLVER, TwitterPost)
MEDIA = ArchiveKind(MEDIA_RESOLVER, TwitterMedia)
_KINDS = {"users": USER, "posts": POST, "media": MEDIA}
KINDS = tuple(_KINDS)

Record = dict[str, typing.Any]
Identity = tuple[str, str]


@dataclass(frozen=True)
class TwitterWriteResult:
  changed: frozenset[Identity]
  block_ids: dict[str, dict[str, int]]


def _json(value: object) -> str:
  return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


async def normalize_media_availability(uow: GraphUnitOfWork) -> int:
  """Repair legacy inline records for clients reading the raw graph."""
  await uow.blocks.acquire_transaction_lock(TWITTER_WRITE_LOCK)
  rows = await uow.blocks.find_json_field_many(
    (MEDIA_RESOLVER,), "unavailable", ("Available",), lock=True
  )
  for row in rows:
    fields = json.loads(row.content)
    del fields["unavailable"]
    row.content = _json(fields)
  if rows:
    await uow.blocks.save_many(rows)
  return len(rows)


type PostLink = typing.Literal["reply", "quote", "repost"]
type Reference = (
  tuple[PostLink, tuple[typing.Literal["posts"], str], None]
  | tuple[typing.Literal["media"], tuple[typing.Literal["media"], str], int]
)


def _media_ids(post: Record) -> list[str]:
  ids = post.get("mediaIds", [])
  if "article" not in post:
    return ids
  article = post["article"]
  cover = [article["coverMediaId"]] if "coverMediaId" in article else []
  return [*ids, *cover, *article.get("mediaIds", ())]


def _post_links(post: Record) -> Iterable[tuple[PostLink, str]]:
  for field, kind in (("replyTo", "reply"), ("quote", "quote")):
    if field in post:
      yield kind, post[field]["postId"]
  if "repostOf" in post:
    yield "repost", post["repostOf"]


def _references(post: Record) -> Iterable[Reference]:
  for position, media_id in enumerate(dict.fromkeys(_media_ids(post))):
    yield "media", ("media", media_id), position
  for kind, identity in _post_links(post):
    yield kind, ("posts", identity), None


def _record(item: TwitterRecord) -> Record:
  return item.model_dump(mode="json", exclude_unset=True)


def _selection(
  batch: TwitterBatch, primary: tuple[str, ...]
) -> tuple[list[Record], list[TwitterMedia]]:
  """Walk only the selected Posts and their captured context, including cycles."""
  # Repeated observations can be the very same object. Each needs its own dump.
  index = {post.id: i for i, post in enumerate(batch.posts)}
  pending = set(primary)
  if not pending <= index.keys():
    raise ValueError("Bookmark primary IDs must have captured Post records")
  selected: dict[str, Record] = {}
  while pending:
    identity = pending.pop()
    record = selected[identity] = _record(batch.posts[index[identity]])
    for _, target in _post_links(record):
      if target in index and target not in selected:
        pending.add(target)
  # Traverse the last capture of an ID, but merge all its observations in input order.
  chosen = [
    selected[p.id] if i == index[p.id] else _record(p)
    for i, p in enumerate(batch.posts)
    if p.id in selected
  ]
  media = {identity for post in chosen for identity in _media_ids(post)}
  return chosen, [item for item in batch.media if item.id in media]


def _reference_content(kind: str, position: int | None) -> str:
  content: Record = {"schema": REFERENCE_SCHEMA, "type": kind}
  if position is not None:
    content["position"] = position
  return _json(content)


def is_archive_reference(content: str, *, author_only: bool = False) -> bool:
  try:
    value = json.loads(content)
  except ValueError:
    return False
  if not isinstance(value, dict) or value.pop("schema", None) != REFERENCE_SCHEMA:
    return False
  kind = value.pop("type", None)
  if author_only:
    return not value and kind == "author"
  if kind == "media":
    position = value.pop("position", None)
    return not value and type(position) is int and position >= 0
  return not value and kind in ("author", "reply", "quote", "repost")


async def _load_roots(
  identities: Collection[Identity],
  uow: GraphUnitOfWork,
  *,
  include_legacy: bool = False,
) -> dict[Identity, BlockModel]:
  result: dict[Identity, BlockModel] = {}
  for kind in KINDS:
    ids = {native_id for candidate_kind, native_id in identities if candidate_kind == kind}
    resolvers = (_KINDS[kind].resolver,)
    if include_legacy and kind == "posts":
      resolvers += (LEGACY_POST_RESOLVER,)
    candidates = await uow.blocks.find_json_field_many(resolvers, "id", ids)
    for block in sorted(
      candidates,
      key=lambda block: (block.resolver == LEGACY_POST_RESOLVER, row_id(block)),
    ):
      native_id = str(json.loads(block.content)["id"])
      result.setdefault((kind, native_id), block)
  return result


async def persist_twitter(
  batch: TwitterBatch,
  uow: GraphUnitOfWork,
  *,
  text_policy: TextPolicy = "replace",
  user_identities: Collection[TwitterIdentity] = (),
  primary_post_ids: tuple[str, ...] | None = None,
) -> TwitterWriteResult:
  """Merge a complete batch without committing the caller's graph transaction.

  Supplement captures retain an already known body while adding other facts.
  Capture adapters choose that policy; persistence does not identify providers.
  Only a standalone profile write may modify users. A post carries its author's
  UID and links an existing User if available. Bookmark actors require roots.
  """
  posts, media = (
    _selection(batch, primary_post_ids)
    if primary_post_ids is not None
    else (map(_record, batch.posts), batch.media)
  )
  profiles = () if batch.posts or batch.media else batch.users
  incoming: dict[Identity, Record] = {}
  for kind, group in (
    ("users", map(_record, profiles)),
    ("posts", posts),
    ("media", map(_record, media)),
  ):
    for record in group:
      add_capture(incoming.setdefault((kind, record["id"]), {}), record)
  await uow.blocks.acquire_transaction_lock(TWITTER_WRITE_LOCK)
  identities = set(incoming) | {("users", user.id) for user in user_identities}
  authors = {
    key: ("users", record["authorId"])
    for key, record in incoming.items()
    if key[0] == "posts"
  }
  identities.update(
    target for key in authors for _, target, _ in _references(incoming[key])
  )
  roots = await _load_roots(identities | set(authors.values()), uow, include_legacy=True)
  changed: set[Identity] = set()
  references: dict[Identity, tuple[Reference, ...]] = {}
  new: list[tuple[Identity, BlockForm]] = []
  updated: list[BlockModel] = []
  for key in sorted(identities):
    root = roots.get(key)
    archive = _KINDS[key[0]]
    merged = incoming.get(key, {"id": key[1]})
    existing: Record | None = None
    if root is not None and root.resolver == archive.resolver:
      existing = json.loads(root.content)
      if text_policy == "supplement" and "text" in existing:
        merged.pop("text", None)
      merged = merge_archive_record(existing, merged)
    if key[0] == "media" and merged.get("unavailable") in (None, "Available"):
      merged.pop("unavailable", None)
    if key in incoming:
      archive.model.model_validate(merged)
    if key[0] == "posts":
      references[key] = tuple(_references(merged))
    if root is not None and key not in incoming:
      continue
    content = _json(merged)
    if root is None:
      new.append((key, BlockForm(resolver=archive.resolver, content=content)))
    elif content == _json(existing):
      continue
    else:
      root.content = content
      root.resolver = archive.resolver
      root.storage = None
      updated.append(root)
    changed.add(key)
  for (key, _), root in zip(
    new, await uow.blocks.create_many(form for _, form in new), strict=True
  ):
    roots[key] = root
  await uow.blocks.save_many(updated)

  retained = {
    target for links in references.values() for _, target, _ in links
  } - roots.keys()
  if retained:
    roots.update(await _load_roots(retained, uow, include_legacy=True))
    absent = sorted(retained - roots.keys())
    placeholders = await uow.blocks.create_many(
      BlockForm(resolver=_KINDS[key[0]].resolver, content=_json({"id": key[1]}))
      for key in absent
    )
    roots.update(zip(absent, placeholders, strict=True))

  desired: set[tuple[int, int, str]] = set()
  post_ids: set[int] = set()
  author_edge = _reference_content("author", None)
  for key, author in authors.items():
    root_id = row_id(roots[key])
    post_ids.add(root_id)
    if author in roots:
      desired.add((root_id, row_id(roots[author]), author_edge))
    desired.update(
      (root_id, row_id(roots[target]), _reference_content(kind, position))
      for kind, target, position in references[key]
    )
  # Explicitly saving a profile after its posts makes those posts navigable.
  # Only reconcile the author edge of posts outside this write.
  profile_ids = {uid for kind, uid in incoming if kind == "users"}
  linked_posts: set[int] = set()
  if profile_ids:
    for post in await uow.blocks.find_json_field_many(
      (POST_RESOLVER,), "authorId", profile_ids
    ):
      uid = str(json.loads(post.content)["authorId"])
      linked_posts.add(row_id(post))
      desired.add((row_id(post), row_id(roots["users", uid]), author_edge))
  stale: list[int] = []
  for relation in await uow.relations.get_outgoing_many(post_ids | linked_posts):
    if not is_archive_reference(
      relation.content, author_only=relation.from_block_id in linked_posts
    ):
      continue
    identity = (relation.from_block_id, relation.to_block_id, relation.content)
    if identity in desired:
      desired.remove(identity)
    elif relation.id is not None:
      stale.append(relation.id)
  await uow.relations.delete_many(stale)
  await uow.relations.create_many(
    RelationCreateForm(from_block_id=source, to_block_id=target, content=content)
    for source, target, content in sorted(desired)
  )
  block_ids: dict[str, dict[str, int]] = {kind: {} for kind in KINDS}
  for (kind, identity), root in roots.items():
    block_ids[kind][identity] = row_id(root)
  if media and uow.job_admission is not None:
    from .media_collection import enqueue_media_collection

    await enqueue_media_collection(media, block_ids["media"], uow.job_admission)
  return TwitterWriteResult(changed=frozenset(changed), block_ids=block_ids)


async def write_twitter(batch: TwitterBatch) -> TwitterWriteResult:
  async with graph_uow(admit_jobs=True) as uow:
    return await persist_twitter(batch, uow)


@dataclass(frozen=True)
class TwitterReadResult:
  records: dict[Identity, TwitterRecord]
  invalid: frozenset[Identity]


async def read_twitter(identities: Collection[Identity]) -> TwitterReadResult:
  async with graph_uow() as uow:
    roots = await _load_roots(identities, uow)
    records: dict[Identity, TwitterRecord] = {}
    invalid: set[Identity] = set()
    for key, root in roots.items():
      try:
        value = _KINDS[key[0]].stored.validate_json(root.content)
      except pydantic.ValidationError:
        invalid.add(key)
        continue
      if not isinstance(value, TwitterIdentity):
        records[key] = value
  return TwitterReadResult(records=records, invalid=frozenset(invalid))
