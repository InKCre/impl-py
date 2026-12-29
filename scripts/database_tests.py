"""在当前工作树运行测试。可追加路径、-k 和 -m 来缩小范围。

pdm run test:offline
  运行离线测试，不需要数据库或外部服务。

pdm run test:database --isolated
  用 Docker Compose 启动并回收独占数据库。可追加测试路径和 -k 表达式。
pdm run test:database --isolated --with-offline
  在同一进程混跑离线和数据库用例，排查测试间的影响。
pdm run test:mail
  验收邮件采集、回填和附件。需要 Dovecot 2.4。
pdm run test:accounting
  验收会计全年流程和 GnuCash 导入。
pdm run test:bill-scale
  在独占库测量 3500 条模拟流水的导入、复核和过账。
pdm run test:database
  手工选库。INKCRE_TEST_DATABASE_URL 和 MIGRATION_DATABASE_URL 须指向同一个
  可丢弃的独占库。回归会清空数据，禁止使用共享联调库。

真实模型验收可能产生费用。用 pdm run -l 查看各场景命令，传 --isolated
自动创建临时库，或指定 INKCRE_TEST_DATABASE_URL 使用已初始化的空独占库。
凭据说明见 docs/40-deployment/development-environment.md。

只列出用例可加 --collect-only，无需启动数据库。
"""

import argparse
from contextlib import AsyncExitStack, ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Literal

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from inkcre_core.database_contract.constants import CORE_RUNTIME_ROLE
from scripts.dev_database_provider import (
  ComposeProject,
  available_port,
  close_database_access,
  open_database_access,
  resolve_database_provider,
)


def start_isolated(cleanup: ExitStack | AsyncExitStack, database: str) -> None:
  """Own the entire cluster. Initializing roles in a shared cluster can rotate passwords."""
  provider, _ = resolve_database_provider()
  name = f"inkcre-test-{secrets.token_hex(8)}"
  owner = f"owner_{secrets.token_hex(8)}"
  password = secrets.token_hex(32)
  runtime = secrets.token_hex(32)
  # Do not let ambient libpq overrides or Compose substitutions redirect this run.
  for key in tuple(os.environ):
    if key == "COMPOSE_PROFILES" or key.startswith(("PG", "POSTGRES_")):
      del os.environ[key]
  directory = cleanup.enter_context(TemporaryDirectory(prefix="inkcre-test-"))
  project = ComposeProject(provider, name, Path(directory) / "compose.env")
  project.configure(
    {
      "POSTGRES_USER": owner,
      "POSTGRES_PASSWORD": password,
      "POSTGRES_DB": database,
      "COMPOSE_PROFILES": "isolated-tests",
    }
  )
  print(f"Starting {name} ({provider.kind})", file=sys.stderr, flush=True)
  cleanup.callback(project.run, "down", "--volumes")
  project.run("up", "--no-build", "--wait", "postgres-test")
  published = project.port("postgres-test", 5432)
  port = available_port() if provider.kind == "ssh" else published
  tunnel = open_database_access(
    provider, name, {"postgres": port}, {"postgres": published}, None
  )
  cleanup.callback(close_database_access, provider, tunnel)
  target = f"127.0.0.1:{port}/{database}"
  runtime_url = f"postgresql+psycopg://{CORE_RUNTIME_ROLE}:{runtime}@{target}"
  os.environ.update(
    INKCRE_ENV_FILE="",
    DATABASE_URL=runtime_url,
    INKCRE_TEST_DATABASE_URL=runtime_url,
    MIGRATION_DATABASE_URL=f"postgresql+psycopg://{owner}:{password}@{target}",
  )
  subprocess.run(
    [sys.executable, "scripts/database.py", "init", "--profile", "development"],
    check=True,
    stdout=sys.stderr,
    env={
      **os.environ,
      "CORE_DATABASE_PASSWORD": runtime,
      "POSTGREST_DATABASE_PASSWORD": secrets.token_hex(32),
    },
  )


def report_database() -> None:
  for label, variable in (
    ("Runtime", "INKCRE_TEST_DATABASE_URL"),
    ("Migration", "MIGRATION_DATABASE_URL"),
  ):
    if not os.environ.get(variable):
      raise SystemExit(
        "Run pdm run test:database --isolated or set INKCRE_TEST_DATABASE_URL and "
        "MIGRATION_DATABASE_URL for the same disposable database."
      )
    try:
      url = make_url(os.environ[variable])
    except (ArgumentError, ValueError):
      raise SystemExit(f"{variable} must be a valid database URL") from None
    print(
      f"{label} database selected by {variable}: "
      f"host={url.host!r}, port={url.port}, "
      f"database={url.query.get('dbname', url.database)!r}",
      flush=True,
    )


type _Group = Literal["offline", "database", "acceptance"]


@dataclass(frozen=True)
class _Suite:
  groups: tuple[_Group, ...]
  root: Path | None = None

  def run(self, filters: list[str]) -> int:
    # A positional directory would add ALL its tests even with a single node ID.
    defaults = ["-o", f"testpaths={self.root}"] if self.root else []
    return pytest.main(["-q", "-rs", *defaults, *filters], plugins=[self])

  def includes(self, item: pytest.Item) -> bool:
    if self.root and not item.path.is_relative_to(self.root.absolute()):
      return False
    if item.get_closest_marker("acceptance"):
      return "acceptance" in self.groups
    return ("database" if item.get_closest_marker("database") else "offline") in self.groups

  def pytest_collection_modifyitems(
    self, config: pytest.Config, items: list[pytest.Item]
  ) -> None:
    # Independent of -m so an extra filter can only narrow the selected suite.
    selected, skipped = [], []
    for item in items:
      (selected if self.includes(item) else skipped).append(item)
    if skipped:
      config.hook.pytest_deselected(items=skipped)
      items[:] = selected


def main(args: list[str]) -> int:
  parser = argparse.ArgumentParser(
    description=__doc__,
    formatter_class=argparse.RawDescriptionHelpFormatter,
    allow_abbrev=False,
    fromfile_prefix_chars="@",
  )
  parser.add_argument("--isolated", action="store_true", help="临时创建并回收独占数据库")
  group = parser.add_mutually_exclusive_group()
  group.add_argument("--offline", action="store_true", help="离线回归")
  group.add_argument(
    "--with-offline", action="store_true", help="在数据库回归中加入离线测试"
  )
  group.add_argument("--mail", action="store_true", help="邮件验收，自动使用临时库")
  group.add_argument("--live", metavar="PATH", help="真实模型验收路径，可能产生费用")
  options, filters = parser.parse_known_args(args)
  collect = {"--co", "--collect-only"}.intersection(filters)
  if options.offline:
    return _Suite(("offline",)).run(filters)
  if options.mail:
    suite = _Suite(("offline", "database", "acceptance"), Path("tests/extensions/mail"))
  elif options.live:
    suite = _Suite(("acceptance",), Path(options.live))
  else:
    suite = _Suite(("database", "offline") if options.with_offline else ("database",))

  with ExitStack() as cleanup:
    if not collect and (options.isolated or options.mail):
      try:
        start_isolated(cleanup, "inkcre_mail_acceptance" if options.mail else "inkcre")
      except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Isolated database failed: {error}") from None
    if not collect and (not options.live or options.isolated):
      report_database()
    return suite.run(filters)


if __name__ == "__main__":
  raise SystemExit(main(sys.argv[1:]))
