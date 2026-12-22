from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from inkcre_core import current_core
from inkcre_core.business.peer import PeerHTTPOutbound, PeerManager, PeerOutcomeUnknown
from inkcre_core.business.peer.main import _Candidate
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.peer import (
  PEER_HTTP_PROTOCOL,
  PeerCapabilityAdvertisement,
  PeerInboundInterface,
  PeerModel,
)


@pytest.mark.parametrize(
  "failure", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout]
)
@pytest.mark.parametrize("broken_trace", [False, True])
def test_only_retry_when_execution_cannot_have_started(
  monkeypatch, async_runner, failure, broken_trace
):
  if broken_trace:
    from inkcre_core.libs.obsrv.telemetry import _Runtime

    tracer = MagicMock()
    tracer.start_span.return_value.set_attribute.side_effect = RuntimeError("trace failed")
    monkeypatch.setattr(current_core(), "telemetry", _Runtime(tracer=tracer))

  def candidate(name: str) -> _Candidate:
    return _Candidate(
      PeerModel(id=uuid4(), name=name),
      PeerCapabilityAdvertisement(
        id="example.save",
        inbound=PeerInboundInterface(
          protocol=PEER_HTTP_PROTOCOL,
          parameters={"method": "POST", "url": f"https://{name}.invalid/save"},
        ),
      ),
    )

  peers = (candidate("first"), candidate("second"))
  monkeypatch.setattr(PeerManager, "_candidates", AsyncMock(return_value=peers))
  monkeypatch.setitem(current_core().outbounds, PEER_HTTP_PROTOCOL, PeerHTTPOutbound)
  request = AsyncMock(side_effect=[failure("timeout"), httpx.Response(201)])
  monkeypatch.setattr(httpx.AsyncClient, "request", request)

  save = PeerManager.delegate("example.save", {"body": {"value": 42}})
  if failure is httpx.ConnectTimeout:
    result = async_runner.run(save)
    assert isinstance(result, dict) and result["status"] == 201
    assert request.await_count == 2
    assert request.await_args_list[-1].kwargs["url"] == "https://second.invalid/save"
  else:
    with pytest.raises(PeerOutcomeUnknown):
      async_runner.run(save)
    request.assert_awaited_once()


def test_http_distinguishes_omitted_body_from_json_null(monkeypatch, async_runner):
  requests = []

  async def send(_client, request, **_kwargs):
    requests.append((request.content, request.headers.get("content-type")))
    return httpx.Response(204)

  monkeypatch.setattr(httpx.AsyncClient, "send", send)
  outbound = PeerHTTPOutbound(
    PeerModel(id=uuid4(), name="target"),
    {"method": "POST", "url": "http://peer.test/action"},
  )
  payloads: tuple[JSONValue, ...] = ({}, {"body": None}, {"body": {"x": None}})
  for payload in payloads:
    async_runner.run(outbound.execute(payload))
  assert requests == [
    (b"", None),
    (b"null", "application/json"),
    (b'{"x":null}', "application/json"),
  ]
