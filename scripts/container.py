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


def main(argv: list[str] | None = None) -> int:
  match argv if argv is not None else sys.argv[1:]:
    case ["_provision_extensions", report]:
      return _provision_extensions(Path(report))
    case ["web"]:
      return _web()
    case ["ready"]:
      return _database(["ready"])
    case ["db", command, *args]:
      return _database([command, *args])
    case _:
      print("usage: container.py <ready, web, db <command>>", file=sys.stderr)
      return 2


if __name__ == "__main__":
  raise SystemExit(main())
