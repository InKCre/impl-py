"""Heroku container delivery. Database identity and recovery belong to the target."""

import json
import shlex
import sys
import time

from .checks import require


class HerokuApp:
  name = "Heroku"

  def __init__(self, app, run):
    self.app = app
    self.registry = f"registry.heroku.com/{app}/web"
    self.run = run

  def command(self, *command):
    return self.run("heroku", *command, "--app", self.app).stdout.strip()

  def database_url(self):
    return self.command("config:get", "DATABASE_URL")

  def preflight(self):
    self.run(
      sys.executable,
      "-m",
      "deploy.integrations.chatgpt.heroku",
      "preflight",
      "--app",
      self.app,
    )

  def release(self):
    self.run(
      "heroku",
      "container:release",
      "web",
      "--app",
      self.app,
      timeout=300,
      allow_failure=True,
    )

  def rollback_command(self, version):
    return shlex.join(["heroku", "releases:rollback", f"v{version}", "--app", self.app])

  def release_state(self):
    deadline = time.monotonic() + 180
    while True:
      releases = sorted(
        json.loads(self.command("releases", "--json", "--num", "100")),
        key=lambda release: release["version"],
        reverse=True,
      )
      require(releases, "Heroku returned no release records.")
      latest = releases[0]
      if latest["status"] != "pending":
        break
      require(time.monotonic() < deadline, "Heroku release is still pending.")
      time.sleep(3)
    current = [row for row in releases if row["current"]]
    require(
      len(current) == 1
      and current[0]["status"] == "succeeded"
      and latest["status"] in {"succeeded", "failed", "expired"},
      "Could not identify the active successful Heroku release.",
    )
    return latest["version"], latest["status"], current[0]["version"]

  def verify(self, version, wait):
    self.run(
      sys.executable,
      "-m",
      "deploy.integrations.chatgpt.heroku",
      "verify",
      "--app",
      self.app,
      "--total-wait-seconds",
      str(wait),
      "--release",
      str(version),
      timeout=wait + 90,
    )
    require(
      self.release_state()[2] == version, "Heroku release changed during verification."
    )
    print(
      f"ChatGPT and enabled Extensions verified on {self.app}, release v{version}.",
      flush=True,
    )
