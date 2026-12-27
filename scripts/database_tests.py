"""在当前工作树运行 PostgreSQL 回归。以下命令均可追加 pytest 参数。

pdm run test:database --isolated
  用 Docker Compose 启动并回收独占数据库。可追加测试路径和 -k 表达式。
pdm run test:mail
  验收邮件采集、回填和附件。需要 Dovecot 2.4。
pdm run test:accounting
  验收会计全年流程和 GnuCash 导入。
pdm run test:bill-scale
  在独占库测量 3500 条模拟流水的导入、复核和过账。
pdm run test:database
  手工选库。INKCRE_TEST_DATABASE_URL 和 MIGRATION_DATABASE_URL 须指向同一个
  可丢弃的独占库。回归会清空数据，禁止使用共享联调库。

只列出用例可加 --collect-only，无需启动数据库。
"""

from contextlib import AsyncExitStack, ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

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


def run_tests(args: list[str]) -> int:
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
  return pytest.main(["-q", "-rs", *args])


def main(args: list[str]) -> int:
  mail = args[:1] == ["--mail"]
  isolated = mail or args[:1] == ["--isolated"]
  selection = ["tests/extensions/mail"] if mail else ["-m", "database"]
  filters = args[1:] if isolated else args
  if {"-h", "--help"}.intersection(filters):
    print(__doc__)
    return 0
  tests = [*selection, *filters]
  if {"--co", "--collect-only"}.intersection(filters):
    return pytest.main(["-q", *tests])
  if not isolated:
    return run_tests(tests)
  try:
    with ExitStack() as cleanup:
      start_isolated(cleanup, "inkcre_mail_acceptance" if mail else "inkcre")
      return run_tests(tests)
  except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
    raise SystemExit(f"Isolated database failed: {error}") from None


if __name__ == "__main__":
  raise SystemExit(main(sys.argv[1:]))
