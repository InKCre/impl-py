import json
import time
from collections.abc import Callable, Iterable
from datetime import UTC
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from functools import cached_property
from typing import Any, cast

import httpx
import jwt
from jsonpointer import JsonPointer, JsonPointerException
from pydantic import BaseModel, FiniteFloat, TypeAdapter

from .connection import Connection
from .errors import CommandError

_number = TypeAdapter(FiniteFloat).validate_python


def _json(data: bytes) -> Any:
    return json.loads(data, parse_constant=_number, parse_float=_number)


class _Manifest(BaseModel):
    value: object
    parts: dict[str, str]


def decode(response: httpx.Response) -> Any:
    if response.status_code == 204:
        return None
    content_type = response.headers.get("content-type", "")
    media = content_type.partition(";")[0].strip().lower()
    if media == "application/octet-stream":
        return response.content
    if media != "multipart/related":
        return _json(response.content)

    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + response.content
    )
    root, *parts = message.iter_parts()
    manifest = _Manifest.model_validate(_json(cast(bytes, root.get_payload(decode=True))))
    binaries: dict[str, bytes] = {}
    for part in parts:
        (header,) = part.get_all("Content-ID", [])
        cid = str(header).strip("<>")
        payload = part.get_payload(decode=True)
        if not cid or cid in binaries or not isinstance(payload, bytes):
            raise ValueError("invalid attachment")
        binaries[cid] = payload

    value = manifest.value
    for pointer, ref in manifest.parts.items():
        target = JsonPointer(pointer)
        if target.resolve(value) is not None:
            raise ValueError("expected an empty attachment slot")
        value = target.set(value, binaries[ref.removeprefix("cid:")], inplace=bool(pointer))
    return value


def retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0.0, date.timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        return None


class _CoreREST[ClientT: (httpx.Client, httpx.AsyncClient)]:
    def __init__(self, select_connection: Callable[[], Connection], client: ClientT):
        self.select_connection = select_connection
        self.client = client

    @cached_property
    def connection(self) -> Connection:
        return self.select_connection()

    @property
    def base_url(self) -> str:
        return str(self.connection.base_url).rstrip("/")

    def build_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        content: Iterable[bytes] | None = None,
        authenticated: bool = True,
        timeout: float | None = None,
    ) -> httpx.Request:
        url = self.base_url + path
        headers = {}
        if authenticated:
            issued = int(time.time()) - 5
            token = jwt.encode(
                {
                    "role": "authenticated",
                    "iss": "inkcre-peer",
                    "aud": "inkcre-api",
                    "iat": issued,
                    "exp": issued + 15 * 60,
                },
                self.connection.jwt_secret,
                algorithm="HS256",
            )
            headers["Authorization"] = f"Bearer {token}"
        try:
            return self.client.build_request(
                method,
                url,
                headers=headers,
                params={k: v for k, v in params.items() if v is not None} if params else None,
                json=body,
                content=content,
                timeout=self.client.timeout if timeout is None else timeout,
            )
        except ValueError as error:
            raise CommandError(
                "无法编码 HTTP 请求，请检查数值范围和文本编码", exit_code=2
            ) from error

    @staticmethod
    def read_response(response: httpx.Response) -> Any:
        if response.is_error:
            try:
                payload = _json(response.content)
                detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
            except (json.JSONDecodeError, UnicodeDecodeError):
                detail = response.text
            except (ValueError, RecursionError):
                detail = "Core 返回了无效的错误详情"
            if response.status_code == 422 and isinstance(detail, list):
                for issue in detail:
                    if isinstance(issue, dict):
                        issue.pop("input", None)
            raise CommandError(
                detail,
                status=response.status_code,
                retry_after=retry_after(response.headers.get("retry-after")),
            )
        try:
            return decode(response)
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            RecursionError,
            JsonPointerException,
        ) as error:
            # A pointer error can quote the full document, including unrelated secrets.
            reason = (
                str(error) if isinstance(error, json.JSONDecodeError) else "请检查 JSON 或附件索引"
            )
            raise CommandError(
                f"无法解码 Core 响应: {reason}", status=response.status_code
            ) from error


class CoreRESTClient(_CoreREST[httpx.Client]):
    def __init__(self, connection: Connection):
        super().__init__(lambda: connection, httpx.Client(timeout=30))

    def close(self) -> None:
        self.client.close()

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        return self.read_response(self.client.send(self.build_request(method, path, **kwargs)))


class AsyncCoreRESTClient(_CoreREST[httpx.AsyncClient]):
    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        return self.read_response(
            await self.client.send(self.build_request(method, path, **kwargs))
        )
