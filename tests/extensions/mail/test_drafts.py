"""Drive the Mail draft endpoints against a disposable graph and loopback IMAP."""

from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
import re
import socketserver
from threading import Thread
from typing import cast

import fastapi
import httpx
import pydantic
import pytest

from app.settings import settings
from extensions.mail import Extension
from extensions.mail.adapter import create_mail_adapter
from extensions.mail.drafts import PrepareDraft
from extensions.mail.reconcile import MailGraphReconciler
from extensions.mail.schema import (
  CanonicalEmail,
  CanonicalMailbox,
  MailboxFact,
  MailSourceConfig,
  MailSourceState,
  MessageFact,
)
from extensions.mail.source import Source
from inkcre_core.auth import create_peer_jwt
from inkcre_core.business.source import SourceManager
from inkcre_core.persistence.source.uow import source_uow


ORIGINAL = (
  b"From: Publisher <author@example.test>\r\n"
  b"Reply-To: contact@example.test\r\n"
  b"To: local@example.test\r\n"
  b"Cc: innocent@example.test\r\n"
  b"Subject: Example\r\n"
  b"Message-ID: <original@example.test>\r\n"
  b"References: <older@example.test>\r\n\r\n"
)


class DraftServer(socketserver.ThreadingTCPServer):
  def __init__(self):
    super().__init__(("127.0.0.1", 0), DraftHandler)
    self.commands: list[bytes] = []
    self.messages: list[bytes] = []
    self.original = ORIGINAL
    self.uid_validity = 42
    self.folder_flags = b"\\Drafts"


class DraftHandler(socketserver.StreamRequestHandler):
  def handle(self):
    server = cast(DraftServer, self.server)
    self.wfile.write(b"* OK test IMAP ready\r\n")
    selected = b""
    while request := self.rfile.readline():
      tag, command = request.rstrip(b"\r\n").split(b" ", 1)
      server.commands.append(command)
      reply = b"OK done"
      if command == b"CAPABILITY":
        self.wfile.write(b"* CAPABILITY IMAP4rev1 SPECIAL-USE\r\n")
      elif command.startswith(b"LOGIN "):
        pass
      elif command.startswith(b"LIST "):
        self.wfile.write(
          b'* LIST () "/" "INBOX"\r\n* LIST ('
          + server.folder_flags
          + b') "/" "My Drafts"\r\n'
        )
      elif command.startswith(b"EXAMINE "):
        selected = command.removeprefix(b"EXAMINE ")
        count = 1 if selected == b'"INBOX"' else len(server.messages)
        self.wfile.write(
          b"* %d EXISTS\r\n* OK [UIDVALIDITY %d] valid\r\n" % (count, server.uid_validity)
        )
        reply = b"OK [READ-ONLY] examined"
      elif command.upper().startswith(b"UID SEARCH HEADER MESSAGE-ID "):
        self.wfile.write(
          b"* SEARCH"
          + b"".join(b" %d" % i for i in range(1, len(server.messages) + 1))
          + b"\r\n"
        )
      elif command.startswith(b"UID FETCH "):
        uids = map(int, command.split()[2].split(b","))
        for uid in uids:
          if selected == b'"INBOX"':
            data = server.original
            field = b"BODY[HEADER]"
          else:
            parsed = BytesParser(policy=default).parsebytes(server.messages[uid - 1])
            data = (f"Message-ID: {parsed['Message-ID']}\r\n\r\n").encode()
            field = b"BODY[HEADER.FIELDS (MESSAGE-ID)]"
          self.wfile.write(
            b"* %d FETCH (UID %d %s {%d}\r\n" % (uid, uid, field, len(data))
            + data
            + b")\r\n"
          )
      elif command.startswith(b'APPEND "My Drafts" (\\Draft) '):
        length = re.search(rb"\{(\d+)\}$", command)
        assert length is not None
        self.wfile.write(b"+ literal ready\r\n")
        server.messages.append(self.rfile.read(int(length[1])))
        assert self.rfile.read(2) == b"\r\n"
      elif command == b"LOGOUT":
        self.wfile.write(b"* BYE good bye\r\n" + tag + b" OK done\r\n")
        return
      else:
        reply = b"BAD unexpected command"
      self.wfile.write(tag + b" " + reply + b"\r\n")


@contextmanager
def imap_server():
  with DraftServer() as server:
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
      yield server
    finally:
      server.shutdown()
      worker.join()


@pytest.mark.parametrize(
  "address",
  ["a@", "a@.host", "a@example.test,b@example.test", "a@x\r\nBcc: b@x", "Name <a@x>"],
)
def test_prepare_rejects_non_addr_spec(address):
  with pytest.raises(pydantic.ValidationError):
    PrepareDraft(source=1, sender=address)


@pytest.mark.database
def test_prepare_and_save_endpoints(async_runner):
  with imap_server() as server:

    async def journey():
      await SourceManager.sync_source_types_async()
      config = MailSourceConfig.model_validate(
        {
          "parameters": {
            "host": "127.0.0.1",
            "port": server.server_address[1],
            "security": "plain",
            "username": "local@example.test",
            "password": "isolated-test-secret",
          }
        }
      )
      mail_type = f"{Source.__module__}.{Source.__qualname__}"
      source = await SourceManager.create(mail_type, config=config.model_dump(mode="json"))
      other = await SourceManager.create(mail_type, config=config.model_dump(mode="json"))
      assert source.id and other.id
      state = MailSourceState(
        binding=create_mail_adapter(config.protocol, config.parameters).binding
      )
      async with source_uow() as uow:
        source.state = state.model_dump(mode="json")
        await uow.sources.save(source)
        reconciler = await MailGraphReconciler.for_source(uow, source)
        mailbox = await reconciler.ensure_mailbox(
          MailboxFact(
            mailbox=CanonicalMailbox(name="INBOX"),
            uid_validity=42,
          )
        )
        email = await reconciler.reconcile_message(
          mailbox,
          MessageFact(
            uid=1, uid_validity=42, root=CanonicalEmail(message_id="original@example.test")
          ),
        )
      assert email.id
      api = fastapi.FastAPI()
      router = fastapi.APIRouter(prefix="/mail", dependencies=Extension.api_dependencies())
      Extension._register_apis(router)
      api.include_router(router)
      headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://test"
      ) as client:
        prepare = {
          "source": source.id,
          "sender": "local@example.test",
          "to": ["friend@example.test"],
          "subject": "你好",
          "body": "Hello\nBcc: innocent@example.test",
        }
        endpoint = "/mail/drafts/prepare"
        assert (await client.post(endpoint, json=prepare)).status_code == 401
        preview = await client.post(endpoint, json=prepare, headers=headers)
        assert preview.status_code == 200, preview.text
        first = preview.json()
        assert not server.commands
        assert "isolated-test-secret" not in preview.text
        save = {"draft": first["draft"], "sha256": first["sha256"]}
        assert (await client.post("/mail/drafts/save", json=save)).status_code == 401
        bad_save = {**save, "sha256": "a" * 64}
        assert (
          await client.post("/mail/drafts/save", json=bad_save, headers=headers)
        ).status_code == 422
        assert not server.commands
        saved = await client.post("/mail/drafts/save", json=save, headers=headers)
        assert saved.status_code == 200, (saved.text, server.commands)
        assert saved.json()["mailbox"] == "My Drafts"
        assert not saved.json()["already_present"]
        assert server.messages == [first["message"].encode("ascii")]
        message = BytesParser(policy=default).parsebytes(server.messages[0])
        assert message["Subject"] == "你好"
        assert message["To"].addresses[0].addr_spec == "friend@example.test"
        assert message["Bcc"] is None
        assert "Bcc: innocent@example.test" in message.get_content()
        retried = await client.post("/mail/drafts/save", json=save, headers=headers)
        assert retried.status_code == 200, retried.text
        assert retried.json()["already_present"]
        assert len(server.messages) == 1

        reply = {
          "source": source.id,
          "sender": "local@example.test",
          "reply_to": email.id,
          "body": "Thanks",
        }
        invalid = await client.post(
          endpoint, json={**reply, "source": other.id}, headers=headers
        )
        assert invalid.status_code == 422
        server.uid_validity = 43
        invalid = await client.post(endpoint, json=reply, headers=headers)
        assert invalid.status_code == 502
        server.uid_validity = 42
        replied = await client.post(endpoint, json=reply, headers=headers)
        assert replied.status_code == 200, replied.text
        draft = replied.json()
        assert draft["draft"]["to"] == ["contact@example.test"]
        assert draft["draft"]["cc"] == []
        assert draft["draft"]["subject"] == "Re: Example"
        assert draft["draft"]["in_reply_to"] == "<original@example.test>"
        assert draft["draft"]["references"] == [
          "<older@example.test>",
          "<original@example.test>",
        ]
        server.folder_flags = b""
        save_reply = {"draft": draft["draft"], "sha256": draft["sha256"]}
        assert (
          await client.post("/mail/drafts/save", json=save_reply, headers=headers)
        ).status_code == 422
        saved_reply = await client.post(
          "/mail/drafts/save", json={**save_reply, "mailbox": "My Drafts"}, headers=headers
        )
        assert saved_reply.status_code == 200, saved_reply.text
        assert len(server.messages) == 2
        assert not any(
          command.startswith((b"STORE", b"UID STORE", b"EXPUNGE", b"UID COPY"))
          for command in server.commands
        )
        assert any(b"BODY.PEEK[HEADER]" in command for command in server.commands)
        server.original = ORIGINAL.replace(
          b"contact@example.test", b"contact@example.test, other@example.test"
        )
        assert (await client.post(endpoint, json=reply, headers=headers)).status_code == 422
        async with source_uow() as uow:
          changed = await uow.sources.get(source.id)
          assert changed is not None
          changed.config = {
            **changed.config,
            "parameters": {
              **changed.config["parameters"],
              "username": "other@example.test",
            },
          }
          await uow.sources.save(changed)
        before = len(server.commands)
        invalid = await client.post("/mail/drafts/save", json=save, headers=headers)
        assert invalid.status_code == 422
        assert len(server.commands) == before

    async_runner.run(journey())
