import ast
from pathlib import Path


def test_foundations_do_not_import_retrieval_program():
  root = Path(__file__).resolve().parents[2]
  independent = [
    "inkcre_core/business/feature_retrieval",
    "inkcre_core/business/graph_retrieval",
    "inkcre_core/business/graph_navigation_retrieval",
    "inkcre_core/business/lexical_retrieval",
    "inkcre_core/business/semantic_retrieval",
    "inkcre_core/business/retrieval.py",
    "inkcre_core/business/info_base/tools.py",
    "inkcre_core/schemas/retrieval.py",
    "inkcre_core/schemas/feature_retrieval.py",
    "inkcre_core/schemas/graph_retrieval.py",
    "app/business/sink/contracts.py",
    "app/business/sink/agent_query.py",
  ]
  for name in independent:
    path = root / name
    for source in path.rglob("*.py") if path.is_dir() else (path,):
      for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
          imports = [alias.name for alias in node.names]
          if isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
          assert all("retrieval_program" not in module.split(".") for module in imports), (
            source
          )
