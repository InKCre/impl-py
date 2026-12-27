"""Exercise the real CLI, including credentials and transport setup, without a live Peer."""

import json
from collections.abc import Awaitable, Callable
from contextlib import closing
from functools import partial
from unittest.mock import Mock, patch

import httpx
from click.testing import CliRunner, Result

from inkcre_cli.command import Invocation
from inkcre_cli.connection import Connection
from inkcre_cli.main import cli


def invoke(
    arguments: list[str],
    handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> Result:
    connection = Connection(
        base_url="http://core.test", jwt_secret="test-only-secret-at-least-32-bytes"
    )
    transport = httpx.MockTransport(handler)
    with (
        closing(Invocation()) as invocation,
        patch.object(invocation, "selected_connection", return_value=connection),
        patch.object(httpx, "Client", partial(httpx.Client, transport=transport)),
        patch.object(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport)),
    ):
        return CliRunner().invoke(cli, ["--json", *arguments], obj=invocation)


def exchange(
    arguments: list[str], receipt: dict, *, status: int = 200
) -> tuple[httpx.Request, dict]:
    response = httpx.Response(status, json=receipt)
    send = Mock(return_value=response)
    result = invoke(arguments, send)
    if result.exit_code:
        raise AssertionError(result.output) from result.exception
    send.assert_called_once()
    return response.request, json.loads(result.output)
