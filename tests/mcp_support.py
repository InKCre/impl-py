"""MCP transport and per-scenario Postgres privileges."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, AsyncExitStack
from dataclasses import asdict
import json
import os
import uuid

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.database_contract import INTERNAL_SCHEMA
from app.database_contract.connection import normalized_database_url
from inkcre_core import Core
from inkcre_core.database_contract.profile import (
  BUILTIN_JOB_TYPES,
  BUILTIN_STORAGE_TYPES,
  BUILTIN_STORAGES,
)
from inkcre_core.schemas import Base
from tests.database import TEST_ENGINE


async def call_tool(client, tool, *, error=False, **arguments):
  response = await client.call_tool(tool, arguments)
  assert response.is_error == error, response
  assert response.structured_content is not None
  if tool in {"query", "invoke_resolver_methods"} and not error:
    assert (
      json.loads(response.content[0].model_dump()["text"]) == response.structured_content
    )
  return response.structured_content


async def scan_pages(call, tool, **arguments):
  """Request one item at a time and return both the rows and a resumable cursor."""
  rows, cursors = [], {}
  while True:
    page = await call(tool, limit=1, **arguments)
    assert len(page["results"]) <= 1
    rows.extend(page["results"])
    cursor = page["next_cursor"]
    if cursor is None:
      return rows, next(iter(cursors), None)
    assert cursor not in cursors, (tool, cursor)
    cursors[cursor] = None
    arguments["cursor"] = cursor


async def discover(call):
  catalogs, cursors = {}, {}
  for name in ("resolvers", "source_types", "storage_types", "storages"):
    catalogs[name], cursors[name] = await scan_pages(call, "meta_discover", collection=name)
  resolvers = {row["id"] for row in catalogs["resolvers"]}
  assert "core.text.v1" in resolvers and "legacy/unloaded" not in resolvers
  assert catalogs["source_types"] and catalogs["storage_types"]
  return catalogs, cursors


@asynccontextmanager
async def connect_mcp(url: str, pat: str) -> AsyncGenerator[Client, None]:
  async with (
    httpx2.AsyncClient(headers={"Authorization": f"Bearer {pat}"}, trust_env=False) as wire,
    Client(streamable_http_client(url, http_client=wire), mode="legacy") as client,
  ):
    yield client


@asynccontextmanager
async def mcp_database(*, read_only: bool) -> AsyncGenerator[tuple[sa.Engine, Core], None]:
  """Use the owner only for setup. Run the Sink through a separate runtime engine."""
  schema = f"mcp_{uuid.uuid4().hex}"
  options = {"schema_translate_map": {"inkcre": schema}}
  with TEST_ENGINE.connect() as connection:
    role = connection.scalar(sa.text("SELECT current_user"))
  async with AsyncExitStack() as cleanup:
    owner = sa.create_engine(
      normalized_database_url(os.environ["MIGRATION_DATABASE_URL"]),
      poolclass=NullPool,
      execution_options=options,
    )
    cleanup.callback(owner.dispose)

    def drop_schema():
      with owner.begin() as connection:
        connection.execute(sa.schema.DropSchema(schema, cascade=True))

    with owner.begin() as connection:
      connection.execute(sa.schema.CreateSchema(schema))
      quote = connection.dialect.identifier_preparer.quote_identifier
      grants = [f"USAGE ON SCHEMA {quote(schema)}"]
      if read_only:
        tables = [
          Base.metadata.tables[f"inkcre.{name}"]
          for name in ("storage_types", "storages", "blocks", "sources_types")
        ]
        Base.metadata.create_all(connection, tables=tables)
        grants.append(f"SELECT ON ALL TABLES IN SCHEMA {quote(schema)}")
      else:
        Base.metadata.create_all(connection)
        for name, catalog in (
          ("storage_types", BUILTIN_STORAGE_TYPES),
          ("storages", BUILTIN_STORAGES),
          ("job_types", BUILTIN_JOB_TYPES),
        ):
          table = Base.metadata.tables[f"inkcre.{name}"]
          connection.execute(table.insert(), [asdict(row) for row in catalog])
        connection.execute(
          sa.text(
            "CREATE TRIGGER set_jobs_lifecycle_timestamps BEFORE UPDATE "
            f'ON "{schema}".jobs FOR EACH ROW EXECUTE FUNCTION '
            f'"{INTERNAL_SCHEMA}".set_job_lifecycle_timestamps()'
          )
        )
        grants.extend(
          (
            f"ALL ON ALL TABLES IN SCHEMA {quote(schema)}",
            f"USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {quote(schema)}",
          )
        )
      for grant in grants:
        connection.execute(sa.text(f"GRANT {grant} TO {quote(role)}"))
    cleanup.callback(drop_schema)

    engine = create_async_engine(
      TEST_ENGINE.url,
      execution_options=options,
      connect_args={
        "options": "-c default_transaction_read_only=on -c statement_timeout=5000"
      }
      if read_only
      else {},
    )
    cleanup.push_async_callback(engine.dispose)
    core = Core(engine)
    cleanup.push_async_callback(core.aclose)
    with core.bind():
      yield owner, core
