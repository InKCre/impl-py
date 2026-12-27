"""Layer and transaction rules for Ruff's runtime file set."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import sys

from _tooling import run_command

ROOT = Path(__file__).resolve().parents[1]
DB = ("sqlalchemy.", "sqlmodel.", "psycopg.")
SESSIONS = {"Session", "AsyncSession", "sessionmaker", "async_sessionmaker"}
FACTORIES = SESSIONS | {"create_engine", "create_async_engine"}
QUERIES = SESSIONS | {"select", "insert", "update", "delete", "text"}
LIFECYCLE = {"begin", "begin_nested", "commit", "rollback", "close"}
BORROWED = "<borrowed session>"
CORE = {"inkcre_core.Core", "inkcre_core.context.Core"}
CORE_ACCESS = {
  f"app.core.CORE.{field}" for field in ("engine", "sessions", "statement_sessions")
}
CURRENT = {"inkcre_core.current_core", "inkcre_core.context.current_core"} | CORE


class Ownership(ast.NodeVisitor):
  """Follow direct bindings. A class shares only its constructor's self attributes."""

  def __init__(self, path: Path):
    self.path = path
    self.package = ".".join(path.parts[:-1])
    layer = ".".join(path.parts[:2])
    shared = layer in ("inkcre_core.libs", "inkcre_core.utils")
    persistence = layer in ("inkcre_core.persistence", "app.persistence")
    uow = persistence and path.name == "uow.py"
    self.repository = persistence and not uow
    self.business = path.parts[0] == "extensions" or layer in (
      "inkcre_core.business",
      "app.business",
      "app.routes",
    )
    self.blocked = set[str]()
    if shared or layer == "app.routes":
      self.blocked.update(("app.persistence", "inkcre_core.persistence"))
    if shared or persistence:
      self.blocked.update(("app.business", "inkcre_core.business"))
    if not (uow or path == Path("run.py")):
      self.blocked.add("app.engine")
    self.names: dict[str, str] = {}
    self.errors: set[tuple[int, str]] = set()

  def resolve(self, node: ast.expr) -> str:
    if isinstance(node, ast.Name):
      return self.names.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
      name = f"{self.resolve(node.value)}.{node.attr}"
      return BORROWED if name == "self._session" else self.names.get(name, name)
    if isinstance(node, ast.Call) and self.resolve(node.func) in CURRENT:
      return "app.core.CORE"
    return ""

  def check(self, node: ast.stmt | ast.expr, name: str) -> None:
    module = ".".join(name.split(".")[:2])
    if module in self.blocked:
      self.errors.add((node.lineno, f"{self.package} 不能直接依赖 {module}。"))
    if self.business and (
      name.startswith(DB) and name.rsplit(".", 1)[-1] in QUERIES or name in CORE_ACCESS
    ):
      self.errors.add((node.lineno, "业务和路由通过仓储执行 SQL。"))

  def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
    prefix = ""
    if isinstance(node, ast.ImportFrom):
      try:
        prefix = resolve_name("." * node.level + (node.module or ""), self.package) + "."
      except ImportError:
        self.errors.add((node.lineno, "相对导入越过了顶层包。"))
        return
    for alias in node.names:
      name = prefix + alias.name
      self.names[alias.asname or alias.name] = name
      self.check(node, name)

  visit_ImportFrom = visit_Import

  def visit_ClassDef(self, node: ast.ClassDef) -> None:
    outer = self.names
    self.names = outer.copy()
    for stmt in sorted(node.body, key=lambda n: getattr(n, "name", "") != "__init__"):
      self.visit(stmt)
    self.names = outer

  def annotation(self, node: ast.expr) -> str:
    match node:
      case ast.Constant(value=str(source)):
        try:
          return self.annotation(ast.parse(source, mode="eval").body)
        except SyntaxError:
          return ""
      case ast.BinOp(left, ast.BitOr(), right):
        return self.annotation(left) or self.annotation(right)
      case ast.Subscript(wrapper, items):
        kind = self.resolve(wrapper).rsplit(".", 1)[-1]
        args = items.elts if isinstance(items, ast.Tuple) else [items]
        if kind in ("Optional", "Annotated"):
          return self.annotation(args[0]) if args else ""
        if kind == "Union":
          return next(filter(None, map(self.annotation, args)), "")
    name = self.resolve(node)
    if name.startswith(DB) and name.endswith(".AsyncSession"):
      return BORROWED
    return "app.core.CORE" if name in CORE else ""

  def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
    outer = self.names
    args = node.args
    params = {
      arg.arg: self.annotation(arg.annotation) if arg.annotation else ""
      for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
      if arg.arg != "self"
    }
    self.names = outer | params
    self.generic_visit(node)
    if node.name == "__init__":
      outer.update((k, v) for k, v in self.names.items() if k.startswith("self."))
    self.names = outer

  visit_AsyncFunctionDef = visit_FunctionDef

  def visit_Assign(self, node: ast.Assign | ast.AnnAssign) -> None:
    self.generic_visit(node)
    if node.value is not None:
      value = self.resolve(node.value)
      for target in node.targets if isinstance(node, ast.Assign) else (node.target,):
        self.names[ast.unparse(target)] = value

  visit_AnnAssign = visit_Assign

  def visit_Call(self, node: ast.Call) -> None:
    name = self.resolve(node.func)
    if (
      name.startswith(DB)
      and name.rsplit(".", 1)[-1] in FACTORIES
      and self.path != Path("inkcre_core/context.py")
    ):
      self.errors.add((node.lineno, "会话及其工厂只由 inkcre_core.context 创建。"))
    self.generic_visit(node)

  def visit_Attribute(self, node: ast.Attribute) -> None:
    self.check(node, self.resolve(node))
    if self.repository and node.attr in LIFECYCLE and self.resolve(node.value) == BORROWED:
      self.errors.add((node.lineno, "会话或事务的生命周期归 UoW。"))
    self.generic_visit(node)


def inspect_source(path: Path, source: str) -> list[str]:
  checker = Ownership(path)
  try:
    checker.visit(ast.parse(source, filename=str(path)))
  except SyntaxError as error:
    return [f"{path}:{error.lineno}: {error.msg}"]
  return [f"{path}:{n}: {why}" for n, why in sorted(checker.errors)]


def self_check() -> None:
  assert inspect_source(Path("inkcre_core/libs/a.py"), "from ..business import source")
  assert inspect_source(Path("inkcre_core/utils/a.py"), "import inkcre_core.persistence")
  assert inspect_source(Path("app/routes/a.py"), "from .. import persistence")
  assert inspect_source(
    Path("app/business/a.py"), "import sqlalchemy as sa\nread=sa.select"
  )
  repo = Path("inkcre_core/persistence/x/repository.py")
  source = """from sqlalchemy.ext.asyncio import AsyncSession as S
async def save(db: S | None):
  alias = db
  await alias.flush()
"""
  assert not inspect_source(repo, source)
  commit = source.replace("flush", "commit")
  assert inspect_source(repo, commit)
  assert not inspect_source(repo.with_name("uow.py"), commit)


def main() -> int:
  self_check()
  args = ("-m", "ruff", "check", "--config", "ruff.database.toml", "--show-files")
  files = run_command(sys.executable, args, ROOT)
  if not files or files.returncode:
    raise SystemExit(files.stderr if files else "无法运行 Ruff，请先执行 pdm run doctor。")
  errors = []
  for file in files.stdout.splitlines():
    path = Path(file)
    errors.extend(inspect_source(path.relative_to(ROOT), path.read_text()))
  if errors:
    print(*errors, sep="\n")
  return int(bool(errors))


if __name__ == "__main__":
  raise SystemExit(main())
