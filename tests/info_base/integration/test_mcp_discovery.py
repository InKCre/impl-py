"""Read-only role/SQL whitelist regression, separate from mounted HTTP acceptance."""

import base64
import json
import re
import uuid

from mcp import MCPError
from mcp.client import Client
import pydantic
import pytest
import sqlalchemy
import sqlalchemy.event

from app.business.sink.mcp import MCPSink
from app.business.sink.projection import encode_selector
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverMethodError,
  register_core_resolvers,
)
from inkcre_core.business.info_base.resolver.text import TextResolver
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.source import SourceBase, SourceManager
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.storage import StorageModel, StorageTypesModel
from inkcre_core.schemas.sink import SinkModel
from inkcre_core.schemas.source import SourceTypesModel
from tests.mcp_support import mcp_database

pytestmark = pytest.mark.database


async def test_metadata_and_condition_pages_never_load_secrets_or_handlers(monkeypatch):
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})
  monkeypatch.setattr(SourceManager, "_SOURCE_CLASSES", {})
  storage_classes = StorageManager._STORAGE_CLASSES.copy()
  monkeypatch.setattr(StorageManager, "_STORAGE_CLASSES", {})
  secret = uuid.uuid4().hex
  sink = MCPSink(SinkModel(id=1, type="core.mcp.v1", config={"pat": "test-only"}))
  server = sink._create_server()

  async with mcp_database(read_only=True) as (engine, core):
    read_engine = core.engine
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
      statements.append(statement)

    sqlalchemy.event.listen(read_engine.sync_engine, "before_cursor_execute", capture)
    async with Client(server, mode="legacy") as client:

      async def call(tool, **arguments):
        response = await client.call_tool(tool, arguments)
        assert not response.is_error, response
        data = response.structured_content
        assert data is not None and secret not in json.dumps(data)
        return data

      collections = ("resolvers", "source_types", "storage_types", "storages")
      for collection in collections:
        assert (await call("meta_discover", collection=collection))["results"] == []
      register_core_resolvers()
      StorageManager._STORAGE_CLASSES.update(storage_classes)

      solves = []

      class LocalText(TextResolver, rso_type="test.read.v1"):
        async def _get_solved_content(self, **options: bool) -> str:
          solves.append(self.block_id)
          return await super()._get_solved_content(**options)

        def read_local(self) -> str:
          self._block.content += "!"
          return self._block.content

        def read_record(self) -> BlockModel:
          return self._block

        def read_broken(self) -> str:
          raise UnknownResolverMethodError("missing nested read")

      class Config(pydantic.BaseModel):
        token: str

      class LocalSource(SourceBase, config_cls=Config):
        """A locally registered collection implementation."""

        async def collect(self, job, config):
          raise AssertionError("Metadata must not collect")

      local_type = f"{LocalSource.__module__}.{LocalSource.__qualname__}"
      with engine.begin() as connection:
        connection.execute(
          sqlalchemy.insert(StorageTypesModel),
          [
            {
              "id": "http",
              "description": "HTTP bytes",
              "config_schema": {"default": secret},
            },
            {
              "id": "missing.package.Storage",
              "description": "Retired" * 200,
              "config_schema": {"default": secret},
            },
          ],
        )
        connection.execute(
          sqlalchemy.insert(StorageModel),
          [
            {"id": -4, "type": "http", "nickname": None, "config": {"pat": secret}},
            {
              "id": -1,
              "type": "missing.package.Storage",
              "nickname": "Archive" * 100,
              "config": {"password": secret},
            },
            {"id": 10, "type": "http", "nickname": "Remote", "config": {}},
          ],
        )
        connection.execute(
          sqlalchemy.insert(SourceTypesModel),
          [
            {
              "id": local_type,
              "description": "Local",
              "config_schema": {"default": secret},
            },
            {
              "id": "retired.Source",
              "description": "Catalog only",
              "config_schema": {},
            },
          ],
        )
        connection.execute(
          sqlalchemy.insert(BlockModel).values(created_at=None, updated_at=None),
          [
            {
              "id": 1,
              "resolver": LocalText.__rsotype__,
              "content": "Readable evidence",
              "storage": None,
            },
            {
              "id": 2,
              "resolver": "legacy/unloaded",
              "content": secret * 100000,
              "storage": None,
            },
            {"id": 3, "resolver": "legacy/unloaded", "content": secret, "storage": -1},
            {"id": 4, "resolver": "core.source.v1", "content": secret, "storage": None},
          ],
        )

      def forbidden(*_args, **_kwargs):
        raise AssertionError("Metadata/conditions must not construct or invoke handlers")

      with monkeypatch.context() as guard:
        guard.setattr(ResolverManager, "get", forbidden)
        guard.setattr(StorageManager, "from_record", forbidden)
        guard.setattr(SourceManager, "get_source_ins", forbidden)
        rows_by_collection, cursors = {}, {}
        for collection in collections:
          rows, cursor = [], None
          statement_count = len(statements)
          while True:
            page = await call(
              "meta_discover", collection=collection, limit=1, cursor=cursor
            )
            rows.extend(page["results"])
            cursor = page["next_cursor"]
            if cursor is None:
              break
            cursors.setdefault(collection, cursor)
          if collection == "resolvers":
            assert len(statements) == statement_count
          rows_by_collection[collection] = rows
        assert [row["id"] for row in rows_by_collection["storages"]] == [-4, -1, 10]
        assert set(rows_by_collection["storages"][0]) == {"id", "type", "nickname"}
        assert len(rows_by_collection["storages"][1]["nickname"]) == 160
        assert len(rows_by_collection["storage_types"][1]["description"]) == 512
        assert [row["id"] for row in rows_by_collection["resolvers"]] == sorted(
          ResolverManager.RESOLVER_CLS
        )
        assert "core.image.v1" in {row["id"] for row in rows_by_collection["resolvers"]}
        assert "legacy/unloaded" not in {
          row["id"] for row in rows_by_collection["resolvers"]
        }
        assert {
          row["id"]: row["registered_locally"] for row in rows_by_collection["source_types"]
        } == {local_type: True, "retired.Source": False}
        assert {
          row["id"]: row["registered_locally"]
          for row in rows_by_collection["storage_types"]
        } == {"http": True, "missing.package.Storage": False}
        filters = {"resolver": {"eq": "legacy/unloaded"}}
        first = await call("query", filters=filters, limit=1)
        second = await call("query", filters=filters, cursor=first["next_cursor"], limit=1)
        assert [row["entity"] for row in first["results"] + second["results"]] == [
          "block:2",
          "block:3",
        ]
        assert second["next_cursor"] is None
        assert all(row["updated_at"] is None for row in second["results"])
        for tool, arguments in (
          (
            "meta_discover",
            {"collection": "source_types", "cursor": cursors["storages"]},
          ),
          ("meta_discover", {"collection": "storages", "cursor": first["next_cursor"]}),
          ("query", {"filters": filters, "cursor": cursors["storages"]}),
          (
            "query",
            {"filters": {"storage": {"eq": -1}}, "cursor": first["next_cursor"]},
          ),
          (
            "query",
            {"filters": filters, "cursor": first["next_cursor"], "labels_only": True},
          ),
          ("query", {"filters": filters, "cursor": "not-a-cursor"}),
        ):
          failed = await client.call_tool(tool, arguments)
          assert failed.is_error
          assert failed.structured_content["error"]["code"] == "invalid_arguments"
        decoded = json.loads(base64.urlsafe_b64decode(first["next_cursor"]))
        for changes in ({"key": 2**100}, {"key": -(2**100)}, {"version": True}):
          cursor = base64.urlsafe_b64encode(
            json.dumps({**decoded, **changes}).encode()
          ).decode()
          failed = await client.call_tool("query", {"filters": filters, "cursor": cursor})
          assert failed.is_error

      opened = await call("open_entities", entities=["block:2", "block:2", "block:-1"])
      first_block, repeated, missing_block = opened["results"]
      assert first_block == repeated
      assert first_block["block"]["resolver"] == "legacy/unloaded"
      assert first_block["block"]["created_at"] is None
      assert missing_block["error"]["code"] == "not_found"
      methods = await call("resolver_methods", blocks=[2])
      assert methods["errors"][0]["error"]["code"] == "unavailable"
      assert statements and all(
        statement.lstrip().startswith("SELECT") for statement in statements
      )
      assert not any(
        re.search(
          r"\b(config|state|content|config_schema|collect_config_schema|backfill_config_schema)\b",
          statement,
        )
        for statement in statements
      )

      read = {"block": 1, "method": "read_local"}
      batch = await call(
        "invoke_resolver_methods",
        calls=[
          read,
          {**read, "block": -1},
          {**read, "arguments": {"extra": secret}},
          {"block": 4, "method": "get_label"},
          {"block": 1, "method": "read_broken"},
          read,
        ],
      )
      first, missing, invalid, malformed, broken, last = batch["results"]
      assert [item["index"] for item in batch["results"]] == list(range(6))
      assert first["result"] == last["result"] == "Readable evidence!"
      assert missing["error"]["code"] == "not_found"
      assert invalid["error"]["code"] == "invalid_arguments"
      # Neither malformed content nor an unknown nested read is a caller error.
      assert malformed["error"]["code"] == broken["error"]["code"] == "failed"
      searches = await call(
        "query",
        query="test",
        features=["lexical"],
        include_info_base=False,
        source_scopes=[{"block": 1}, {"block": 2**31}, {"block": -1}],
      )
      assert [row["error"]["code"] for row in searches["source_results"]] == [
        "unavailable",
        "failed",
        "not_found",
      ]
      batch = await call("read_blocks", blocks=[1, -1, 3, 2**31, 4, 1], content="solved")
      solved, absent, unloaded, overflow, malformed, repeated = batch["results"]
      assert malformed["error"]["code"] == "failed"
      assert overflow["block"] == 2**31 and overflow["error"]["code"] == "not_found"
      assert solves == [1]
      assert solved == repeated
      assert solved == {
        "block": 1,
        "resolver": LocalText.__rsotype__,
        "storage": None,
        "content": "Readable evidence",
        "resource": "inkcre://blocks/1/content/solved/text/root",
      }
      assert absent["block"] == -1 and absent["error"]["code"] == "not_found"
      assert unloaded["block"] == 3 and unloaded["error"]["code"] == "unavailable"
      assert (await call("read_blocks", blocks=[]))["results"] == []
      sqlalchemy.event.remove(read_engine.sync_engine, "before_cursor_execute", capture)
      with engine.begin() as connection:
        connection.execute(
          sqlalchemy.update(BlockModel).filter_by(id=1).values(content="Changed")
        )
      content = await client.read_resource(solved["resource"])
      assert content.contents[0].model_dump()["text"] == "Changed"
      assert solves == [1, 1]
      content = await client.read_resource(first["resource"])
      assert content.contents[0].model_dump()["text"] == "Changed!"

      # A live resource follows published fields, not arbitrary attributes of the result.
      batch = await call(
        "invoke_resolver_methods", calls=[{**read, "method": "read_record"}]
      )
      uri = batch["results"][0]["resource"].removesuffix("root")
      content = await client.read_resource(uri + encode_selector(("content",)))
      assert content.contents[0].model_dump()["text"] == "Changed"
      with pytest.raises(MCPError):
        await client.read_resource(uri + encode_selector(("storage_pointer",)))
