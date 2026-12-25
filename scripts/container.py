import asyncio
import json
import logging
import os
from pathlib import Path
import socket
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


def _web() -> int:
  raw_port = os.getenv("PORT", "8000")
  if not raw_port.isascii() or not raw_port.isdigit() or int(raw_port) > 65535:
    raise SystemExit("PORT must be a valid TCP port")

  with socket.socket() as listener:
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", int(raw_port)))
    listener.listen()
    listener.set_inheritable(True)
    os.execvp(
      sys.executable,
      [sys.executable, "run.py", "--fd", str(listener.fileno()), "--prepare-extensions"],
    )
  return 0


def _provision_extensions(failure_report: Path) -> int:
  from app.business.extension.main import EXTENSION_HOST
  from app.core import CORE
  from app.runtime import ENVIRONMENT_UNCHANGED
  from inkcre_core.libs.obsrv.main import get_logger

  logging.basicConfig()
  get_logger().setLevel(logging.INFO)

  progress = 0
  progress_path = failure_report.with_suffix(".progress")
  checkpoint = progress_path.with_suffix(".tmp")

  def record_progress() -> None:
    nonlocal progress
    progress += 1
    checkpoint.write_text(str(progress), encoding="utf-8")
    checkpoint.replace(progress_path)

  async def provision() -> bool:
    with CORE.bind():
      try:
        return await EXTENSION_HOST.provision_enabled_distributions(
          on_progress=record_progress
        )
      finally:
        await CORE.aclose()

  changed = asyncio.run(provision())
  failure_report.write_text(
    json.dumps(EXTENSION_HOST.startup_install_failures), encoding="utf-8"
  )
  return 0 if changed else ENVIRONMENT_UNCHANGED


def _database(args: list[str]) -> int:
  from scripts.database import main as database_main

  return database_main(args)


def _ready() -> int:
  from app.database_contract.readiness import check_database_contract

  result = check_database_contract()
  print(result.reason)
  return 0 if result.ready else 1


COMMANDS = {
  "web": _web,
  "ready": _ready,
}


def _resolve_command(args: list[str]) -> str | None:
  if len(args) >= 2 and args[0] == "db":
    return "db"
  if len(args) == 1 and args[0] in COMMANDS:
    return args[0]
  return None


def main(argv: list[str] | None = None) -> int:
  args = argv if argv is not None else sys.argv[1:]
  if len(args) == 2 and args[0] == "_provision_extensions":
    return _provision_extensions(Path(args[1]))
  command = _resolve_command(args)
  if command is None:
    available = ", ".join([*sorted(COMMANDS), "db <command>"])
    print(f"usage: container.py <{available}>", file=sys.stderr)
    return 2
  if command == "db":
    return _database(args[1:])
  return COMMANDS[command]()


if __name__ == "__main__":
  raise SystemExit(main())
