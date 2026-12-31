import argparse
import json
from pathlib import Path
import sys
import tomllib


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.database_contract.lifecycle import (
  COMMANDS,
  DOCUMENTS,
  OPERATIONS,
  PROFILES,
  initialize,
  reset_development,
)
from app.database_contract.readiness import check_database_contract


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(prog="db")
  commands = parser.add_subparsers(dest="command", required=True)
  with (PROJECT_ROOT / "pyproject.toml").open("rb") as file:
    scripts = tomllib.load(file)["tool"]["pdm"]["scripts"]
  parsers = {}
  for name in COMMANDS:
    description = scripts[f"db:{name}"]["help"]
    parsers[name] = commands.add_parser(name, help=description, description=description)
  parsers["init"].add_argument("--profile", choices=PROFILES, required=True)
  parsers["init"].add_argument(
    "--environment",
    choices=("runtime", "preview", "production"),
    help="用于 runtime 配置。开发库固定为 development",
  )
  parsers["ready"].add_argument("--profile", choices=PROFILES, default="runtime")
  parsers["reset-dev"].add_argument("--confirm", required=True)
  for name in ("ready", *DOCUMENTS):
    parsers[name].add_argument("--json", action="store_true")
  return parser


def main(argv: list[str] | None = None) -> int:
  args = build_parser().parse_args(argv)
  command = args.command
  try:
    if command == "ready":
      result = check_database_contract(args.profile)
      print(json.dumps(result.as_dict(), sort_keys=True) if args.json else result.reason)
      return 0 if result.ready else 1
    if command in DOCUMENTS:
      document = DOCUMENTS[command]()
      print(json.dumps(document, indent=None if args.json else 2, sort_keys=True))
      return 0
    if command == "init":
      initialize(args.profile, environment=args.environment)
    elif command == "reset-dev":
      reset_development(args.confirm)
    else:
      OPERATIONS[command]()
    print(json.dumps({"status": "ok", "command": command}, sort_keys=True))
    return 0
  except Exception as error:
    failure = {
      "status": "error",
      "command": command,
      "reason": "database_contract_operation_failed",
      "error_type": type(error).__name__,
      "detail": str(error),
    }
    print(json.dumps(failure, sort_keys=True), file=sys.stderr)
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
