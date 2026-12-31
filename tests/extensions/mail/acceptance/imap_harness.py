"""Real Dovecot process and external IMAP controls for Mail acceptance."""

from __future__ import annotations

import contextlib
import datetime
import getpass
import grp
import imaplib
import os
from pathlib import Path
import re
import resource
import socket
import subprocess
import tempfile
import time


_APPEND_UID = re.compile(rb"\[APPENDUID\s+\d+\s+(\d+)\]")


class DovecotHarness:
  """Own one disposable loopback Dovecot instance and its external client."""

  username = "acceptance@inkcre.local"
  password = "acceptance-pass"  # noqa: S105 - disposable loopback fixture

  def __init__(self, binary: Path, work_root: Path):
    self.binary = binary.resolve()
    self.work_root = work_root
    self.port = self._reserve_port()

  @staticmethod
  def _reserve_port() -> int:
    with socket.socket() as probe:
      probe.bind(("127.0.0.1", 0))
      return int(probe.getsockname()[1])

  @contextlib.contextmanager
  def running(self):
    # UNIX socket paths must fit even when the checkout and work directory are deep.
    with (
      tempfile.TemporaryDirectory(dir=self.work_root, prefix="inkcre-mail-") as state,
      tempfile.TemporaryDirectory(dir="/tmp", prefix="inkcre-imap-") as sockets,
    ):
      runtime = Path(state)
      (runtime / "mail").mkdir()
      (runtime / "state").mkdir()
      config = runtime / "dovecot.conf"
      config.write_text(
        self._configuration(runtime, Path(sockets) / "run"), encoding="utf-8"
      )
      environment = os.environ.copy()
      if extra := os.getenv("INKCRE_DOVECOT_DYLD_LIBRARY_PATH"):
        current = environment.get("DYLD_LIBRARY_PATH")
        environment["DYLD_LIBRARY_PATH"] = f"{extra}:{current}" if current else extra

      output = runtime / "process.log"
      with (
        output.open("wb") as log,
        subprocess.Popen(  # noqa: S603 - explicit local acceptance binary
          [str(self.binary), "-F", "-c", str(config)],
          cwd=runtime,
          env=environment,
          stdout=log,
          stderr=subprocess.STDOUT,
        ) as process,
      ):
        try:
          self._wait_for_login(process, output)
          yield self
        finally:
          process.terminate()
          try:
            process.wait(timeout=5)
          except subprocess.TimeoutExpired:
            process.kill()

  def _wait_for_login(self, process, output: Path) -> None:
    deadline = time.monotonic() + 10
    last_error = None
    while process.poll() is None and time.monotonic() < deadline:
      try:
        with self.connect():
          return
      except (ConnectionError, OSError, imaplib.IMAP4.error) as error:
        last_error = error
        time.sleep(0.05)
    detail = "\n".join(
      path.read_text(errors="replace")[-2048:] for path in output.parent.glob("*.log")
    )
    raise RuntimeError(f"Dovecot did not become ready: {last_error}\n{detail}")

  @contextlib.contextmanager
  def connect(self):
    client = imaplib.IMAP4("127.0.0.1", self.port)
    try:
      client.login(self.username, self.password)
      yield client
    finally:
      with contextlib.suppress(imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError):
        client.logout()

  def capabilities(self) -> set[str]:
    with self.connect() as client:
      status, values = client.capability()
      if status != "OK":
        raise RuntimeError(f"CAPABILITY failed: {values!r}")
      return {
        capability
        for value in values
        for capability in value.decode("ascii").upper().split()
      }

  def create_mailbox(self, name: str) -> None:
    with self.connect() as client:
      status, detail = client.create(name)
      if status not in {"OK", "NO"}:
        raise RuntimeError(f"CREATE {name!r} failed: {detail!r}")

  def append(
    self,
    mailbox: str,
    message: Path,
    *,
    internal_date: datetime.datetime,
    flags: tuple[str, ...] = (),
  ) -> int:
    rendered_flags = None if not flags else f"({' '.join(flags)})"
    with self.connect() as client:
      status, detail = client.append(
        mailbox,
        rendered_flags,
        internal_date,
        message.read_bytes(),
      )
    if status != "OK":
      raise RuntimeError(f"APPEND {mailbox!r} failed: {detail!r}")
    match = _APPEND_UID.search(b" ".join(detail))
    if match is None:
      raise RuntimeError(f"APPEND did not return one exact UID: {detail!r}")
    return int(match.group(1))

  def flags(self, mailbox: str, uid: int) -> set[str]:
    with self.connect() as client:
      client.select(mailbox)
      status, detail = client.uid("fetch", str(uid), "(FLAGS)")
    if status != "OK":
      raise RuntimeError(f"UID FETCH FLAGS failed: {detail!r}")
    rendered = b" ".join(item for item in detail if isinstance(item, bytes))
    match = re.search(rb"FLAGS \(([^)]*)\)", rendered)
    return set() if match is None else set(match.group(1).decode("ascii").split())

  def replace_flags(self, mailbox: str, uid: int, flags: tuple[str, ...]) -> None:
    with self.connect() as client:
      client.select(mailbox)
      status, detail = client.uid(
        "store",
        str(uid),
        "FLAGS.SILENT",
        f"({' '.join(flags)})",
      )
    if status != "OK":
      raise RuntimeError(f"UID STORE FLAGS failed: {detail!r}")

  def expunge(self, mailbox: str, uid: int) -> None:
    with self.connect() as client:
      client.select(mailbox)
      status, detail = client.uid("store", str(uid), "+FLAGS.SILENT", "(\\Deleted)")
      if status != "OK":
        raise RuntimeError(f"UID STORE \\Deleted failed: {detail!r}")
      status, detail = client.expunge()
      if status != "OK":
        raise RuntimeError(f"EXPUNGE failed: {detail!r}")

  def _configuration(self, runtime: Path, sockets: Path) -> str:
    # macOS uses a signed limit smaller than Dovecot’s "unlimited" sentinel.
    limit = resource.getrlimit(resource.RLIMIT_AS)[1]
    memory = "unlimited" if limit < 0 else f"{limit} B"
    user = getpass.getuser()
    group = grp.getgrgid(os.getgid()).gr_name
    return f"""dovecot_config_version = 2.4.4
dovecot_storage_version = 2.4.4

base_dir = {sockets}
state_dir = {runtime / "state"}
listen = 127.0.0.1
default_client_limit = 32
default_process_limit = 8
default_vsz_limit = {memory}
protocols {{
  imap = yes
}}

auth_allow_cleartext = yes
auth_mechanisms = plain login
ssl = no

mail_home = {runtime / "mail"}
mail_driver = maildir
mail_path = ~/Maildir
mail_uid = {os.getuid()}
mail_gid = {os.getgid()}
first_valid_uid = 1
default_internal_user = {user}
default_login_user = {user}
default_internal_group = {group}

namespace inbox {{
  inbox = yes
  separator = /
}}

passdb static {{
  password = {self.password}
}}

userdb static {{
  allow_all_users = yes
}}

service imap-login {{
  chroot =
  inet_listener imap {{
    port = {self.port}
  }}
}}

service imap-hibernate {{
  executable = imap
}}

log_path = {runtime / "dovecot.log"}
info_log_path = {runtime / "dovecot-info.log"}
"""
