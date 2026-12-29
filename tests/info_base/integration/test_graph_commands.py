"""Real PostgreSQL proof for flat GraphForm submission semantics."""

import asyncio
import datetime
import json
import uuid

import pytest
import sqlalchemy
import sqlalchemy.event
import sqlalchemy.exc
import psycopg.errors
import sqlmodel

from tests.asgi import router_client
from inkcre_core.business.info_base import InfoBaseManager
from inkcre_core.business.info_base.commands import (
  persist_graph,
  submit_graph,
  submit_stars,
)
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.business.info_base.resolver import register_core_resolvers
from tests.database import TestSession
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.info_base.main import (
  GraphBlockForm,
  GraphForm,
  GraphRelationForm,
  InArcForm,
  OutArcForm,
  StarsGraphForm,
)
from inkcre_core.schemas.info_base.relation import RelationForm, RelationModel


pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


async def test_submit_graph_creates_arbitrary_links_and_returns_only_block_mapping():
  graph = GraphForm(
    blocks=(
      GraphBlockForm(id=-4, resolver="core.text.v1", content="first"),
      GraphBlockForm(id=-5, resolver="core.text.v1", content="second"),
    ),
    relations=(
      GraphRelationForm(from_block_id=-4, to_block_id=-5, content="next"),
      GraphRelationForm(from_block_id=-5, to_block_id=-4, content="reference"),
    ),
  )

  result = await submit_graph(graph)
  persisted = [mapping.id for mapping in result.blocks]
  assert all(identity > 0 for identity in persisted)
  mapping = {item.local_id: item.id for item in result.blocks}

  assert result.model_dump() == {
    "blocks": (
      {"local_id": -4, "id": mapping[-4]},
      {"local_id": -5, "id": mapping[-5]},
    )
  }
  with TestSession() as db:
    blocks = tuple(db.get(BlockModel, block_id) for block_id in persisted)
    relations = db.exec(
      sqlmodel.select(RelationModel).where(
        sqlmodel.col(RelationModel.from_block_id).in_(persisted)
      )
    ).all()
  assert [block.content for block in blocks if block is not None] == [
    "first",
    "second",
  ]
  assert {(item.from_block_id, item.content, item.to_block_id) for item in relations} == {
    (mapping[-4], "next", mapping[-5]),
    (mapping[-5], "reference", mapping[-4]),
  }


async def test_repeating_negative_ids_requests_new_blocks_each_time():
  graph = GraphForm(
    blocks=(GraphBlockForm(id=-1, resolver="core.text.v1", content="repeat"),)
  )

  first = (await submit_graph(graph)).blocks[0].id
  second = (await submit_graph(graph)).blocks[0].id

  assert first != second


async def test_recursive_stars_authoring_retains_reconciliation_and_direction():
  register_core_resolvers()
  stars = StarsGraphForm(
    block=BlockForm(resolver="core.text.v1", content="root"),
    out_arcs=(
      OutArcForm(
        relation=RelationForm(content="outgoing"),
        to_graph=StarsGraphForm(block=BlockForm(resolver="core.text.v1", content="out")),
      ),
    ),
    in_arcs=(
      InArcForm(
        relation=RelationForm(content="incoming"),
        from_graph=StarsGraphForm(block=BlockForm(resolver="core.text.v1", content="in")),
      ),
    ),
  )

  draft = InfoBaseManager.normalize_graph(stars, -11)
  assert [
    (edge.from_block_id, edge.to_block_id, edge.content) for edge in draft.relations
  ] == [
    (-11, -12, "outgoing"),
    (-13, -11, "incoming"),
  ]

  first_root = await submit_stars(stars)
  assert first_root.id is not None
  second_root = await submit_stars(stars)
  assert second_root.id == first_root.id

  with TestSession() as db:
    blocks = db.exec(sqlmodel.select(BlockModel)).all()
    by_content = {block.content: block.id for block in blocks}
    relations = db.exec(sqlmodel.select(RelationModel)).all()

  assert len(blocks) == 3
  assert {(item.from_block_id, item.content, item.to_block_id) for item in relations} == {
    (by_content["root"], "outgoing", by_content["out"]),
    (by_content["in"], "incoming", by_content["root"]),
  }


async def test_composed_graph_failure_rolls_back_earlier_graph():

  with pytest.raises(sqlalchemy.exc.IntegrityError) as error:
    async with graph_uow() as uow:
      created = await persist_graph(
        GraphForm(
          blocks=(GraphBlockForm(id=-1, resolver="core.text.v1", content="rolled back"),)
        ),
        uow,
      )
      await persist_graph(
        GraphForm(
          relations=(
            GraphRelationForm(
              from_block_id=created.blocks[0].id,
              to_block_id=2_147_483_647,
              content="invalid target",
            ),
          )
        ),
        uow,
      )
  assert isinstance(error.value.orig, psycopg.errors.ForeignKeyViolation)
  with TestSession() as db:
    assert db.exec(sqlmodel.select(BlockModel)).first() is None


async def test_cancelled_graph_operation_rolls_back_and_releases_connection():
  command = GraphForm(
    blocks=(GraphBlockForm(id=-1, resolver="core.text.v1", content="retried"),)
  )
  with pytest.raises(asyncio.CancelledError):
    async with graph_uow() as uow:
      await persist_graph(command, uow)
      raise asyncio.CancelledError

  result = await submit_graph(command)
  persisted = [item.id for item in result.blocks]
  with TestSession() as db:
    blocks = db.exec(sqlmodel.select(BlockModel)).all()
    assert [block.id for block in blocks] == persisted


async def test_blob_graph_transaction_and_hydration():
  from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
  from inkcre_core.business.info_base.services import BlockService
  from inkcre_core.schemas.info_base.storage import StorageBlobModel

  await StorageManager.setup_builtin_storages_async()
  storage = await StorageManager.get_storage_async(-4)
  assert isinstance(storage, WritableStorage)
  origin = f"test/{uuid.uuid4().hex}"
  metadata = FileMetadata(
    filename="original.bin",
    created_at=datetime.datetime(2026, 12, 19, tzinfo=datetime.UTC),
    origin=origin,
  )
  async with graph_uow() as uow:
    pointer = await storage.create_content(b"transactional bytes", uow.storage)
    content = metadata.wrap(pointer)
    block = await uow.blocks.create(
      BlockForm(storage=-4, resolver="core.file.v1", content=content)
    )
    assert block.id is not None
    persisted_id = block.id
    for storage_id, decoy in (
      (None, content),
      (-4, "bare pointer"),
      (-4, '{"pointer":'),
      (
        -4,
        json.dumps({"pointer": pointer, "file_metadata": {"origin": origin, "size": -1}}),
      ),
    ):
      await uow.blocks.create(
        BlockForm(storage=storage_id, resolver="core.file.v1", content=decoy)
      )
    collection = await uow.blocks.create(
      BlockForm(resolver="core.text.v1", content="collection")
    )
    assert collection.id is not None
    collection_id = collection.id
    await uow.relations.create(collection_id, persisted_id, "member")

  loaded = await BlockService.get(persisted_id)
  assert loaded is not None
  assert loaded.file_metadata == metadata
  assert (loaded.storage, loaded.content, loaded.storage_pointer) == (
    -4,
    content,
    pointer,
  )
  assert await loaded.get_hydrated_content() == b"transactional bytes"
  async with graph_uow() as uow:
    assert [block.id for block in await uow.blocks.get_by_file_origin(origin)] == [
      persisted_id
    ]
    assert await uow.blocks.get_by_file_origin(f"{origin}/other") == ()

    projection = {
      "membership": "member",
      "property_prefix": "property/",
      "projected_resolvers": (),
    }
    before = await uow.relations.publication_digests([collection_id], **projection)
    assert await storage.update_content(pointer, b"replacement bytes", uow.storage)
    after = await uow.relations.publication_digests([collection_id], **projection)
    assert before.keys() == after.keys() == {collection_id}
    assert before != after
  assert await loaded.get_hydrated_content(refresh=True) == b"replacement bytes"

  assert (
    await BlockService.edit_block(persisted_id, resolver="core.file.v1")
  ).file_metadata == metadata
  cleared = await BlockService.edit_block(persisted_id, content=pointer)
  assert cleared.file_metadata is None
  assert await cleared.get_hydrated_content() == b"replacement bytes"
  async with graph_uow() as uow:
    assert await uow.blocks.get_by_file_origin(origin) == ()

  rolled_back_pointer = None
  with pytest.raises(RuntimeError, match="abort graph"):
    async with graph_uow() as uow:
      rolled_back_pointer = await storage.create_content(b"not committed", uow.storage)
      raise RuntimeError("abort graph")
  from inkcre_core.business.info_base.storage.postgresql import PostgreSQLBlobPointer

  blob_id = PostgreSQLBlobPointer.model_validate_json(rolled_back_pointer).blob_id
  with TestSession() as db:
    assert db.get(StorageBlobModel, blob_id) is None


async def test_large_endpoint_scan_emits_each_edge_once_and_can_delete_it():

  async with graph_uow() as graph:
    left, right = await graph.blocks.create_many(
      BlockForm(resolver="core.text.v1", content=value) for value in ("left", "right")
    )
    assert left.id and right.id
    edge = await graph.relations.create(left.id, right.id, "stars")
    assert edge.id
    # All reads cover the same graph, even above the driver's parameter limit.
    endpoints = [left.id, right.id, *range(-70000, 0)]
    assert (await graph.blocks.metadata([*endpoints, 2**63])).keys() == {left.id, right.id}
    assert await graph.blocks.get_many(endpoints, lock=True) == (left, right)
    assert await graph.blocks.get_with_outgoing(
      (), members=[(endpoints, "stars", (left.resolver,))], content_prefix="stars"
    ) == ((left, edge),)
    assert await graph.relations.get_outgoing_many(endpoints, to_ids=endpoints) == (edge,)
    assert await graph.relations.get_endpoint_page(endpoints, endpoint="both") == (edge,)
    keys = tuple(map(str, endpoints))
    assert await graph.blocks.matching_content(left.resolver, (*keys, "left")) == (left,)
    pages = await graph.relations.get_endpoint_pages(
      [(left.id, None)], endpoint="both", contents=(*keys, "stars"), limit=2
    )
    assert pages[left.id, None] == [edge]
    assert await graph.relations.get_path_neighbors(
      [*endpoints, 2**63], endpoint="from", contents=("stars",), limit=2
    ) == (edge,)
    found: list[RelationModel] = []
    await graph.relations.scan_for_endpoints(
      endpoints, contents=("stars",), visit=found.append
    )
    assert [row.id for row in found] == [edge.id]
    await graph.blocks.update_contents({right.id: "end", left.id: "start"})
    assert (left.content, right.content) == ("start", "end")
    assert await graph.blocks.content_with_targets([*endpoints, 2**63], "star") == {
      left.id: ("start", {"stars": [right.id]}),
      right.id: ("end", {}),
    }
    assert await graph.relations.outgoing_targets(endpoints, "stars") == {
      "stars": {left.id: [right.id]}
    }
    await graph.relations.delete_many([edge.id, *range(-70000, 0)])
    assert not await graph.relations.get_for_endpoints(endpoints, contents=("stars",))
    await graph.blocks.delete_many(endpoints)
    assert not await graph.blocks.existing_ids(endpoints)


async def test_github_stars_retain_node_identity_and_reject_ambiguity():
  from extensions.github.resolver import GitHubAccountResolver, GitHubGraphIntegrityError
  from extensions.github.schema import GitHubAccount
  from inkcre_core.business.info_base.commands import persist_stars

  account = GitHubAccount(
    node_id=uuid.uuid4().hex, kind="user", login="before", url="https://github.com/before"
  )
  changed = account.model_copy(update={"login": "after"})

  with pytest.raises(GitHubGraphIntegrityError, match="multiple Blocks"):
    async with graph_uow() as uow:
      first = await persist_stars(GitHubAccountResolver.create_graph(account), uow)
      again = await persist_stars(GitHubAccountResolver.create_graph(changed), uow)
      assert again.id == first.id
      await uow.blocks.create(GitHubAccountResolver.create_block(changed))
      await persist_stars(GitHubAccountResolver.create_graph(account), uow)


async def test_async_entity_routes_preserve_crud_and_hydrated_projection(
  application_core_scope,
):
  from app.routes.block import ROUTER as blocks
  from app.routes.entities import ROUTER as entities
  from app.routes.graph_navigation import ROUTER as navigation
  from app.routes.info_base import ROUTER as graphs
  from app.routes.relation import ROUTER as relations
  from app.routes.resolver import ROUTER as resolvers
  from inkcre_core.business.info_base.resolver.tools import ResolverMetaToolInput, resolver

  ids = []
  async with router_client(
    blocks, entities, relations, resolvers, navigation, graphs
  ) as client:
    for content in ("first", "second", "third"):
      response = await client.post(
        "/blocks", json={"resolver": "core.text.v1", "content": content}
      )
      assert response.status_code == 201
      assert "file_metadata" not in response.json()
      ids.append(response.json()["id"])
    relation = await client.post(
      "/relations", json={"from_": ids[0], "to_": ids[1], "content": "next"}
    )
    assert relation.status_code == 200
    edge = relation.json()
    assert (edge["from_block_id"], edge["to_block_id"]) == (ids[0], ids[1])
    assert "from_" not in edge and "to_" not in edge
    assert (await client.get(f"/relations/by_block/{ids[0]}")).json() == [edge]
    neighborhood = await client.get(f"/relations/{edge['id']}/neighborhood")
    assert neighborhood.json()["graph"]["relations"] == [edge]
    components = await client.post(
      "/graph/components", json={"seed_block_ids": ids[:2], "contents": ["next"]}
    )
    assert components.json()["proof_graph"]["relations"] == [edge]
    path = await client.post(
      "/graph/path", json={"from_block_id": ids[0], "to_block_id": ids[1]}
    )
    assert path.json()["graph"]["relations"] == [edge]
    block_url = f"/blocks/{ids[0]}"
    metadata = {"filename": "note.txt", "created_at": "2026-12-19T00:00:00Z"}
    rejected = await client.patch(block_url, json={"file_metadata": metadata})
    assert rejected.status_code == 422
    content = FileMetadata.model_validate(metadata).wrap("updated")
    patched = await client.patch(block_url, json={"content": content})
    assert patched.status_code == 200
    assert patched.json()["content"] == content
    assert "file_metadata" not in patched.json()
    assert (await client.patch(block_url, json={})).json() == patched.json()
    response = await client.post(
      "/entities/get",
      json={
        "entities": [{"type": "block", "id": ids[0]}],
        "content": "hydrated",
      },
    )
    assert response.status_code == 200
    assert response.json()[0]["hydrated_content"] == content
    assert "file_metadata" not in response.json()[0]
    relation_id = relation.json()["id"]
    refs = [
      {"type": "relation", "id": relation_id},
      {"type": "block", "id": ids[0]},
      {"type": "block", "id": -1},
      {"type": "block", "id": 2**31},
      {"type": "relation", "id": -(2**31) - 1},
      {"type": "block", "id": ids[0]},
    ]
    raw = (await client.post("/entities/get", json={"entities": refs})).json()
    assert [row["id"] for row in raw] == [ref["id"] for ref in refs]
    assert raw[1] == raw[-1] and raw[1]["content"] == content
    assert [row["error"]["code"] for row in raw[2:5]] == ["not_found"] * 3
    preview = await client.post("/entities/get", json={"entities": refs, "content": "none"})
    assert preview.json() == [
      {key: value for key, value in row.items() if key != "content"} for row in raw
    ]
    register_core_resolvers()
    assert (await client.get(f"{block_url}/resolver/methods")).status_code == 200
    assert (await client.get("/blocks/-1/resolver/methods")).status_code == 404
    described = await resolver(
      ResolverMetaToolInput.model_validate(
        {"action": "describe", "block_ids": [ids[0], -1, ids[0]]}
      )
    )
    assert isinstance(described, dict) and described["missing_blocks"] == [-1]
    url = f"/relations/{relation_id}"
    engine = application_core_scope.engine.sync_engine

    def redirect_before_write(_conn, _cursor, sql: str, *_args):
      if sql.startswith("UPDATE"):
        with TestSession() as db:
          db.connection().execute(sqlalchemy.text("SET LOCAL lock_timeout = '1s'"))
          current = db.get(RelationModel, relation_id)
          assert current is not None
          current.to_block_id = ids[2]
          db.commit()

    sqlalchemy.event.listen(engine, "before_cursor_execute", redirect_before_write)
    try:
      repeated = await client.patch(url, json={"content": "next"})
      assert repeated.json()["updated_at"] == relation.json()["updated_at"]
      edited = await client.patch(url, json={"content": "edited", "to_block_id": ids[1]})
      assert edited.json()["content"] == "edited"
      assert edited.json()["to_block_id"] == ids[2]
      assert edited.json()["updated_at"] != relation.json()["updated_at"]
    finally:
      sqlalchemy.event.remove(engine, "before_cursor_execute", redirect_before_write)
    assert (await client.delete(url)).status_code == 204
    assert (await client.delete(url)).status_code == 404
    current = {"from_block_id": ids[1], "to_block_id": ids[2], "content": "next"}
    conflict = {**current, "from_": ids[0]}
    assert (await client.post("/relations", json=conflict)).status_code == 422
    created = await client.post("/relations", json=current)
    assert created.status_code == 200 and created.json().items() >= current.items()
    for endpoints in ({"from_": ids[2], "to_": ids[0]}, current):
      saved = await client.post(
        "/graph", json={"relations": [{"content": "next", **endpoints}]}
      )
      assert saved.status_code == 200
    cleared = await client.patch(block_url, json={"content": "plain text"})
    assert cleared.status_code == 200
    assert cleared.json()["content"] == "plain text"

    # A concurrent cascade cannot return the old endpoint without its edge.
    def delete_after_read(_conn, _cursor, sql: str, *_args):
      if sql.startswith("SELECT"):
        with TestSession.begin() as db:
          db.connection().execute(sqlalchemy.delete(BlockModel).filter_by(id=ids[1]))

    sqlalchemy.event.listen(engine, "after_cursor_execute", delete_after_read)
    try:
      pair = (("block", ids[1]), ("relation", created.json()["id"]))
      assert all(await InfoBaseManager.get_entities(pair))
    finally:
      sqlalchemy.event.remove(engine, "after_cursor_execute", delete_after_read)
    assert await InfoBaseManager.get_entities(pair) == (None, None)
    for block_id in (ids[0], ids[2]):
      url = f"/blocks/{block_id}"
      assert (await client.delete(url)).status_code == 204
      assert (await client.delete(url)).status_code == 404


async def test_legacy_extension_writes_reach_the_same_columns():
  """Released CalDAV updates by keyword, Memos mutates the managed edge."""

  async with graph_uow() as uow:
    blocks = await uow.blocks.create_many(
      BlockForm(resolver="core.text.v1", content=text)
      for text in ("source", "first", "second")
    )
    source, first, second = (block.id for block in blocks)
    assert source is not None and first is not None and second is not None
  async with graph_uow() as uow:
    legacy: dict[str, int] = {"from_": source, "to_": first}
    row = RelationModel(**legacy, content="next")
    assert row.model_dump(exclude={"id", "updated_at"}) == {
      "from_block_id": source,
      "to_block_id": first,
      "content": "next",
    }
    edge = await uow.relations.create(**legacy, content="next")
    assert (edge.from_, edge.to_) == (source, first)
    assert edge.id is not None
    key = edge.id
    redirect: dict[str, int] = {"to_": second}
    await uow.relations.update(key, content="redirect", **redirect)
  async with graph_uow() as uow:
    loaded = await uow.relations.get_by_id(key)
    assert loaded is not None and loaded.to_block_id == second
    loaded.to_ = first
  with TestSession() as db:
    query = sqlmodel.select(RelationModel).where(
      RelationModel.from_ == source, RelationModel.to_ == first
    )
    assert db.exec(query).one().id == key
    assert db.connection().execute(
      sqlalchemy.text("SELECT from_, to_ FROM inkcre.relations WHERE id = :id"),
      {"id": key},
    ).one() == (source, first)
