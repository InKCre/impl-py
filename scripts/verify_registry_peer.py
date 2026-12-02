"""Verify a Registry release through the installed Python Peer."""

from contextlib import contextmanager
from collections.abc import Generator
from hashlib import sha256
from importlib.metadata import distribution, PackageNotFoundError
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import argparse
import json
import os
import subprocess
import sys
import time

import httpx

from app.middleware import create_peer_jwt


def require(condition: bool, message: str) -> None:
  if not condition:
    raise RuntimeError(message)


def installed_wheel_sha256(project: str) -> str | None:
  installed = distribution(project)
  origin = json.loads(installed.read_text("direct_url.json") or "{}")
  return origin.get("archive_info", {}).get("hashes", {}).get("sha256")


def install_runtime(wheel: Path, expected: str, extension_project: str) -> None:
  require(
    sha256(wheel.read_bytes()).hexdigest() == expected, "Runtime wheel digest mismatch"
  )
  subprocess.run(  # noqa: S603
    [sys.executable, "-m", "pip", "install", "--no-deps", "--force-reinstall", str(wheel)],
    check=True,
    stdout=sys.stderr,
  )
  require(
    installed_wheel_sha256("inkcre-extension-runtime-core-py") == expected,
    "Peer interpreter did not install the supplied Runtime wheel",
  )
  try:
    distribution(extension_project)
  except PackageNotFoundError:
    return
  raise RuntimeError("Peer already has the extension before selection")


@contextmanager
def peer(log: Path) -> Generator[subprocess.Popen[bytes], None, None]:
  with log.open("wb") as output:
    process = subprocess.Popen(
      [sys.executable, "scripts/container.py", "web"],
      stdout=output,
      stderr=subprocess.STDOUT,
    )
    try:
      yield process
    except Exception:
      print(log.read_text(), file=sys.stderr)
      raise
    finally:
      if process.poll() is None:
        process.terminate()
        try:
          process.wait(timeout=15)
        except subprocess.TimeoutExpired:
          process.kill()
          process.wait()


def wait_for_boot(
  client: httpx.Client, process: subprocess.Popen[bytes], log: Path, count: int
) -> None:
  deadline = time.monotonic() + 90
  while time.monotonic() < deadline and process.poll() is None:
    if log.read_bytes().count(b"Application startup complete.") >= count:
      try:
        if client.get("/readyz").is_success:
          return
      except httpx.TransportError:
        pass
    time.sleep(0.25)
  raise RuntimeError(f"Peer did not finish startup {count}")


def response(client: httpx.Client, method: str, path: str, **kwargs: Any) -> httpx.Response:
  return client.request(
    method,
    path,
    headers={"Authorization": f"Bearer {create_peer_jwt(os.environ['JWT_SECRET'])}"},
    **kwargs,
  )


def extension_status(result: httpx.Response, extension: str) -> dict[str, Any]:
  if result.status_code >= 400:
    raise RuntimeError(
      f"{result.request.url.path} returned {result.status_code}: {result.text}"
    )
  row = next((row for row in result.json()["extensions"] if row["name"] == extension), None)
  if row is None:
    raise RuntimeError(f"Peer did not report {extension} in management status")
  return row


def check_resolver(client: httpx.Client, resolver: str, expected: int) -> None:
  actual = response(client, "GET", f"/resolvers/{resolver}/methods")
  require(
    actual.status_code == expected,
    f"Resolver returned HTTP {actual.status_code}, expected {expected}",
  )
  if expected == 200:
    require(actual.json()["resolver"] == resolver, "Peer returned an unexpected resolver")


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("runtime_wheel", type=Path)
  parser.add_argument("runtime_sha256")
  parser.add_argument("release_version")
  parser.add_argument("extension_sha256")
  parser.add_argument("extension")
  parser.add_argument("extension_project")
  parser.add_argument("resolver")
  args = parser.parse_args()
  install_runtime(args.runtime_wheel, args.runtime_sha256, args.extension_project)
  extension_path = f"/extensions/{args.extension}"

  with (
    TemporaryDirectory(prefix="inkcre-registry-peer-") as directory,
    httpx.Client(base_url=f"http://127.0.0.1:{os.environ['PORT']}", timeout=90) as client,
  ):
    first_log = Path(directory) / "first.log"
    with peer(first_log) as process:
      wait_for_boot(client, process, first_log, 1)
      check_resolver(client, args.resolver, 404)
      selected = extension_status(
        response(
          client,
          "POST",
          extension_path + "/selection",
          json={"distribution": "python", "version": args.release_version},
        ),
        args.extension,
      )
      require(
        selected["distribution"] == "python"
        and selected["version"] == args.release_version
        and not selected["enabled"],
        "Peer did not persist a disabled, exact selection",
      )
      wait_for_boot(client, process, first_log, 2)
      require(
        installed_wheel_sha256(args.extension_project) == args.extension_sha256,
        "Peer interpreter did not acquire the exact published wheel",
      )
      check_resolver(client, args.resolver, 404)
      enabled = extension_status(
        response(client, "POST", extension_path + "/enable"), args.extension
      )
      require(
        enabled["enabled"]
        and enabled["running"]
        and enabled["loaded_version"] == args.release_version,
        "Peer did not load and run the selected release",
      )
      check_resolver(client, args.resolver, 200)

    reopened_log = Path(directory) / "reopened.log"
    with peer(reopened_log) as process:
      wait_for_boot(client, process, reopened_log, 1)
      check_resolver(client, args.resolver, 200)

  print(
    json.dumps(
      {
        "extension": args.extension,
        "release_version": args.release_version,
        "runtime_sha256": args.runtime_sha256,
        "wheel_sha256": args.extension_sha256,
        "observed": ["selection", "re-exec", "enable", "restart"],
      }
    )
  )


if __name__ == "__main__":
  main()
