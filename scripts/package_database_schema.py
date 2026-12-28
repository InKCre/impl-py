import argparse
import json
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.database_contract.schema_artifact import create_schema_manifest


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--schema", type=Path, required=True)
  parser.add_argument("--roles", type=Path, required=True)
  parser.add_argument("--runtime-contract", type=Path, required=True)
  parser.add_argument("--output", type=Path, required=True)
  parser.add_argument("--source-revision", required=True)
  args = parser.parse_args()
  manifest = create_schema_manifest(
    args.schema, args.roles, args.runtime_contract, args.source_revision
  )
  args.output.write_text(f"{json.dumps(manifest, indent=2, sort_keys=True)}\n")


if __name__ == "__main__":
  main()
