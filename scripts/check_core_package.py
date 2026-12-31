import ast
from email.parser import BytesParser
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import zipfile

from packaging.requirements import Requirement


ROOT = Path(__file__).resolve().parents[1]
APP_PACKAGES = {"fastapi", "starlette", "apscheduler", "asgi-lifespan"}
APP_MODULES = {"app", *(name.replace("-", "_") for name in APP_PACKAGES)}
PROBE = """
import asyncio
import importlib.abc
import sys

class NoApplication(importlib.abc.MetaPathFinder):
  def find_spec(self, fullname, path=None, target=None):
    if fullname.split('.')[0] in APP_MODULES:
      raise AssertionError(f"SDK imported application dependency: {fullname}")

sys.meta_path.insert(0, NoApplication())
from inkcre_core import Core
from inkcre_core.business.info_base import BlockService, submit_graph
from inkcre_core.schemas.info_base.main import GraphForm
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.job import JobManager

async def main():
  core = Core('postgresql+psycopg://unused:x@127.0.0.1:1/unused')
  with core.bind():
    assert PeerManager.get_current_peer_ref() == core.options.peer_id
    assert not await JobManager.run(1)
    JobManager.start()
    await JobManager.shutdown()
    assert not await JobManager.run(1)
  await core.aclose()

asyncio.run(main())
print('Independent wheel import and lifecycle passed; no database contacted')
"""


def check_default_dependencies(metadata: bytes) -> None:
  headers = BytesParser().parsebytes(metadata, headersonly=True)
  for value in headers.get_all("Requires-Dist", []):
    requirement = Requirement(value)
    if requirement.name.lower() in APP_PACKAGES and (
      requirement.marker is None or requirement.marker.evaluate({"extra": ""})
    ):
      raise ValueError(f"Application dependency in default SDK install: {value}")


def main() -> None:
  with tempfile.TemporaryDirectory(prefix="inkcre-sdk-consumer-") as directory:
    wheel_directory = Path(directory) / "wheels"
    consumer = Path(directory) / "consumer"
    subprocess.run(  # noqa: S603 - build checkout using locked PDM interpreter.
      [
        sys.executable,
        "-m",
        "build",
        "--wheel",
        "--no-isolation",
        "--outdir",
        str(wheel_directory),
      ],
      cwd=ROOT,
      check=True,
    )
    wheels = list(wheel_directory.glob("inkcre_core-*.whl"))
    if len(wheels) != 1:
      raise SystemExit("Expected exactly one freshly built SDK wheel")
    with zipfile.ZipFile(wheels[0]) as wheel:
      assert all(
        name.startswith(("inkcre_core/", "inkcre_core-")) for name in wheel.namelist()
      ), "SDK wheel contains App source"
      (metadata,) = (n for n in wheel.namelist() if n.endswith(".dist-info/METADATA"))
      check_default_dependencies(wheel.read(metadata))
      for name in wheel.namelist():
        if not name.endswith(".py"):
          continue
        for node in ast.walk(ast.parse(wheel.read(name))):
          modules = []
          if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
          elif isinstance(node, ast.ImportFrom) and not node.level:
            modules = [node.module or ""]
          assert not any(module.split(".")[0] in APP_MODULES for module in modules), (
            f"Application dependency in SDK: {name}"
          )
      wheel.extractall(consumer)
    environment = {
      key: value
      for key, value in os.environ.items()
      if key not in {"PYTHONPATH", "DATABASE_URL", "JWT_SECRET", "INKCRE_ENV_FILE"}
    }
    subprocess.run(  # noqa: S603 - fixed probe in the current Python environment.
      [sys.executable, "-c", f"APP_MODULES = {APP_MODULES!r}\n" + PROBE],
      cwd=consumer,
      env=environment,
      check=True,
    )


if __name__ == "__main__":
  main()
