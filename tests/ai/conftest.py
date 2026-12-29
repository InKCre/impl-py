"""Exercise the installed provider SDK at its HTTP boundary, without external calls."""

from collections import deque
import json

import httpx
from openai import AsyncOpenAI
import pytest

from inkcre_core.business.ai.dialects import openai_compatible


class Wire:
  def __init__(self):
    self.replies: deque[httpx.Response] = deque()
    self.requests: list[httpx.Request] = []
    self.clients: list[AsyncOpenAI] = []

  def respond(self, *responses: httpx.Response):
    self.replies.extend(responses)

  def send(self, request: httpx.Request):
    self.requests.append(request)
    return self.replies.popleft()

  def client(self, **options):
    transport = httpx.MockTransport(self.send)
    client = AsyncOpenAI(
      **options, http_client=httpx.AsyncClient(transport=transport), max_retries=0
    )
    self.clients.append(client)
    return client

  def bodies(self, path: str) -> list[dict]:
    for request in self.requests:
      assert request.method == "POST" and request.url.path == f"/v1/{path}"
    return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def wire(monkeypatch):
  transport = Wire()
  monkeypatch.setattr(openai_compatible, "AsyncOpenAI", transport.client)
  yield transport
  assert not transport.replies
  assert len(transport.requests) == len(transport.clients)
  assert all(client.is_closed() for client in transport.clients)
