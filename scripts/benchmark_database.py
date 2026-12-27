"""On-demand PostgreSQL benchmark for graph submit and batched Block read use cases."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
import datetime
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time
import uuid

import sqlalchemy
import sqlmodel
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import create_async_engine


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inkcre_core.business.info_base.commands import submit_graph
from inkcre_core.business.info_base.services import get_entity_records
from inkcre_core import Core
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.main import GraphBlockForm, GraphForm, GraphRelationForm


@asynccontextmanager
async def benchmark_core(
  isolated: bool, *prefixes: str, variable: str = "DATABASE_URL", serial: bool = True
) -> AsyncGenerator[Core, None]:
  """Bind only the selected benchmark database. Release it before stopping Compose."""
  async with AsyncExitStack() as cleanup:
    if isolated:
      from scripts.database_tests import start_isolated

      start_isolated(cleanup, prefixes[0].rstrip("_") + "_isolated")
      variable = "DATABASE_URL"
    try:
      url = make_url(os.environ[variable])
    except (KeyError, ValueError, ArgumentError):
      raise SystemExit(
        f"Use --isolated or set {variable} for a disposable database"
      ) from None
    if (
      url.get_backend_name() != "postgresql"
      or url.host not in {"127.0.0.1", "::1", "localhost"}
      or not (url.database or "").startswith(prefixes)
      or url.query.keys() & {"host", "hostaddr", "port", "dbname", "service"}
      or os.environ.get("PGHOSTADDR")
      or os.environ.get("PGSERVICE")
    ):
      raise SystemExit(f"{variable} must target a dedicated local {prefixes} database")
    pool = {}
    if serial:
      pool = {"pool_size": 1, "max_overflow": 0}
      url = url.update_query_dict(
        {"options": "-csearch_path=inkcre,public -cmax_parallel_workers_per_gather=0"}
      )
    engine = create_async_engine(
      url.set(drivername="postgresql+psycopg"), hide_parameters=True, **pool
    )
    cleanup.push_async_callback(engine.dispose)
    async with engine.connect() as connection:
      if (
        await connection.exec_driver_sql("SELECT current_database()")
      ).scalar_one() != url.database:
        raise SystemExit("Connected to a different database than requested")
    core = Core(engine)
    cleanup.push_async_callback(core.aclose)
    with core.bind():
      yield core


def positive(value: str) -> int:
  number = int(value)
  if number < 1:
    raise argparse.ArgumentTypeError("must be positive")
  return number


def latency(samples: list[float]) -> dict[str, float | int]:
  if not samples:
    return {"samples": 0}
  ordered = sorted(samples)
  return {
    "samples": len(samples),
    "p50_ms": round(statistics.median(ordered) * 1000, 3),
    "p95_ms": round(ordered[math.ceil(len(ordered) * 0.95) - 1] * 1000, 3),
  }


async def benchmark(core: Core, nodes: int, iterations: int, concurrency: int) -> dict:
  marker = f"inkcre-db-benchmark:{uuid.uuid4().hex}:"
  writes: list[float] = []
  reads: list[float] = []
  errors: list[str] = []

  async def operation(index: int, *, measured: bool = True) -> None:
    graph = GraphForm(
      blocks=tuple(
        GraphBlockForm(id=-node, resolver="core.text.v1", content=f"{marker}{index}:{node}")
        for node in range(1, nodes + 1)
      ),
      relations=tuple(
        GraphRelationForm(
          from_block_id=-node, to_block_id=-(node + 1), content="benchmark edge"
        )
        for node in range(1, nodes)
      ),
    )
    started = time.perf_counter()
    result = await submit_graph(graph)
    submitted = time.perf_counter()
    blocks, _ = await get_entity_records(tuple(mapping.id for mapping in result.blocks), ())
    finished = time.perf_counter()
    if len(blocks) != nodes:
      raise RuntimeError("Committed graph readback is incomplete")
    if measured:
      writes.append(submitted - started)
      reads.append(finished - submitted)

  async def worker(offset: int) -> None:
    for index in range(offset, iterations, concurrency):
      try:
        async with asyncio.timeout(60):
          await operation(index)
      except Exception as error:
        errors.append(type(error).__name__)

  try:
    async with core.engine.connect() as connection:
      postgres = (
        await connection.execute(sqlalchemy.text("SELECT version()"))
      ).scalar_one()
    async with asyncio.timeout(60):
      await operation(-1, measured=False)
    started = time.perf_counter()
    await asyncio.gather(*(worker(index) for index in range(concurrency)))
    elapsed = time.perf_counter() - started
    return {
      "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
      "revision": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
      ).strip(),
      "python": platform.python_version(),
      "platform": platform.platform(),
      "postgresql": postgres,
      "sqlalchemy": importlib.metadata.version("sqlalchemy"),
      "psycopg": importlib.metadata.version("psycopg"),
      "nodes_per_graph": nodes,
      "relations_per_graph": nodes - 1,
      "iterations": iterations,
      "concurrency": concurrency,
      "elapsed_seconds": round(elapsed, 3),
      "successful_graphs_per_second": round(len(reads) / elapsed, 3),
      "submit_graph": latency(writes),
      "read_blocks": latency(reads),
      "errors": errors,
      "error_rate": len(errors) / iterations,
      "scope": (
        "native application use cases; excludes HTTP transport and external providers"
      ),
    }
  finally:
    async with core.sessions.begin() as session:
      await session.execute(
        sqlalchemy.delete(BlockModel).where(
          sqlmodel.col(BlockModel.content).startswith(marker, autoescape=True),
          sqlmodel.col(BlockModel.resolver) == "core.text.v1",
        )
      )


async def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--isolated", action="store_true", help="使用临时 Docker 数据库")
  parser.add_argument("--nodes", type=positive, default=100)
  parser.add_argument("--iterations", type=positive, default=30)
  parser.add_argument("--concurrency", type=positive, default=4)
  parser.add_argument("--output", type=Path, help="另存一份 JSON 报告")
  args = parser.parse_args()
  async with benchmark_core(args.isolated, "inkcre_bench_", serial=False) as core:
    result = await benchmark(core, args.nodes, args.iterations, args.concurrency)
  document = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
  if args.output:
    args.output.write_text(document)
  print(document, end="")
  return int(bool(result["errors"]))


if __name__ == "__main__":
  raise SystemExit(asyncio.run(main()))
