"""Identity and recovery rules for PostgreSQL deployment targets."""

from datetime import datetime, timedelta
import json
import re
import time
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

from .checks import require


def database_identity(value):
  url = urlsplit(value)
  require(
    url.scheme in {"postgres", "postgresql", "postgresql+psycopg"}
    and url.username
    and url.hostname
    and url.path.startswith("/")
    and len(url.path) > 1
    and not {"host", "hostaddr", "port", "dbname", "service", "user"}.intersection(
      key for key, _ in parse_qsl(url.query, keep_blank_values=True)
    ),
    "Expected a PostgreSQL URL with an explicit host and database.",
  )
  return (
    url.hostname,
    url.port or 5432,
    unquote(url.path[1:]),
  )


class PostgresTarget:
  """A direct PostgreSQL target has no vendor API or managed branch."""

  backup = None
  recovery = None
  recovery_plan = "Direct PostgreSQL, no automatic recovery branch."

  def __init__(self, target):
    self.key = f"postgresql://{target}"
    self.description = f"PostgreSQL {target}"
    self.expected = target

  def resolve(self, owner_url, runtime_url):
    host, port, name = identity = database_identity(owner_url)
    require(
      identity == database_identity(runtime_url)
      and f"{host}:{port}/{name}" == self.expected,
      "Expected PostgreSQL target does not match the owner and runtime URLs.",
    )
    return identity

  def supports_options(self, url):
    return True


class NeonProject:
  recovery_plan = "Create and read back a compute-free Neon branch expiring in seven days."
  recovery = None

  def __init__(self, project, read_json):
    self.key = project
    self.description = f"Neon project {project}"
    self.path = f"/projects/{project}"
    self.read_json = read_json

  def supports_options(self, url):
    # The Neon pooler rejects startup options. The process timeout still applies.
    return not database_identity(url)[0].partition(".")[0].endswith("-pooler")

  @staticmethod
  def identity(url):
    host, port, name = database_identity(url)
    first, dot, suffix = host.partition(".")
    return first.removesuffix("-pooler") + dot + suffix, port, name

  def resolve(self, owner_url, runtime_url):
    identity = self.identity(owner_url)
    require(
      identity == self.identity(runtime_url),
      "The owner and runtime URLs target different databases.",
    )
    endpoints = self.read_json("neonctl", "api", f"{self.path}/endpoints")["endpoints"]
    parents = {item["branch_id"] for item in endpoints if item["host"] == identity[0]}
    require(
      len(parents) == 1,
      "The target database endpoint is not uniquely in this Neon project.",
    )
    return parents.pop()

  def backup(self, parent, when):
    name = f"core-upgrade-{when:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    expires = (when + timedelta(days=7)).isoformat(timespec="seconds")
    self.recovery = f"{name} (creation not confirmed)"
    result = self.read_json(
      "neonctl",
      "api",
      f"{self.path}/branches",
      "--method",
      "POST",
      "--data",
      json.dumps({"branch": {"name": name, "parent_id": parent, "expires_at": expires}}),
    )
    branch_id = result["branch"]["id"]
    require(re.fullmatch(r"br-[a-z0-9-]+", branch_id), "Invalid recovery branch ID.")
    self.recovery = f"{name} ({branch_id}, expires {expires})"
    deadline = time.monotonic() + 45
    for operation in result["operations"]:
      while operation["status"] != "finished":
        require(
          operation["status"] in {"scheduling", "running"} and time.monotonic() < deadline,
          "Neon did not complete the recovery branch operation.",
        )
        operation_id = operation["id"]
        require(re.fullmatch(r"[a-z0-9-]+", operation_id), "Invalid Neon operation ID.")
        time.sleep(2)
        operation = self.read_json(
          "neonctl", "api", f"{self.path}/operations/{operation_id}", timeout=15
        )["operation"]
    path = f"{self.path}/branches/{branch_id}"
    saved = self.read_json("neonctl", "api", path)["branch"]
    endpoints = self.read_json("neonctl", "api", f"{path}/endpoints")["endpoints"]
    require(
      saved["name"] == name
      and saved["parent_id"] == parent
      and datetime.fromisoformat(saved["expires_at"]) == datetime.fromisoformat(expires)
      and endpoints == [],
      "Neon did not confirm the compute-free recovery branch and seven-day expiration.",
    )
