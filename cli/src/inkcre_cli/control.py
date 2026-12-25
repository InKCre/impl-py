"""Extension 管理请求的重载等待。"""

import time
from typing import Any

import httpx

from .command import Invocation
from .errors import CommandError

DEFAULT_BUDGET = 120
_PAUSED = "The Peer is paused while its Python environment is being applied"


def _retry_runtime(error: CommandError) -> bool:
    return (
        error.status == 503
        and (
            error.retry_after is not None
            or error.detail == "Peer runtime is not ready"
            or error.detail == "Peer execution is paused for Python environment application"
            or (
                isinstance(error.detail, str)
                and error.detail.startswith("Peer ")
                and error.detail.endswith(" is unavailable for extension management")
            )
        )
    ) or (error.status == 409 and error.detail == _PAUSED)


def control(
    inv: Invocation,
    method: str,
    path: str,
    *,
    deadline: float | None = None,
    read_only: bool = False,
    timeout: float | None = 30,
    retry: bool = True,
    **kwargs: Any,
) -> Any:
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_BUDGET
    read_only = read_only or method == "GET"
    backoff = 1.0
    last_error: CommandError | httpx.TransportError | None = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            return inv.send(method, path, timeout=min(timeout or remaining, remaining), **kwargs)
        except CommandError as error:
            if not retry or not (
                _retry_runtime(error) or (read_only and error.status in {502, 503, 504})
            ):
                raise
            last_error, delay = error, error.retry_after
        except httpx.TransportError as error:
            if not retry or not (
                read_only or isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
            ):
                raise
            last_error, delay = error, None
        if delay is None:
            delay, backoff = backoff, min(backoff * 2, 5.0)
        delay = max(delay, 0.5)
        if time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)

    if last_error is None:
        raise CommandError("已达到等待上限")
    status = last_error.status if isinstance(last_error, CommandError) else None
    raise CommandError(
        f"等待超时，Peer 运行时重载未完成或仍不可达（最后响应：{last_error}）",
        status=status,
    ) from last_error
