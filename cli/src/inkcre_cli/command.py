import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, Concatenate, Literal
from urllib.parse import quote

import click
from pydantic import BaseModel, TypeAdapter

from . import connection
from .errors import CommandError
from .http import CoreRESTClient
from .output import Output
from .schema import nested, request_schema


class Command(click.Command):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        original = args.copy()
        try:
            return super().parse_args(ctx, args)
        except click.UsageError:
            with self.make_context(
                ctx.info_name,
                original,
                parent=ctx.parent,
                obj=ctx.obj,
                resilient_parsing=True,
                ignore_unknown_options=True,
            ):
                pass
            raise


class Group(Command, click.Group):
    command_class = Command
    group_class = type

    def list_command(
        self,
        path: str,
        help_text: str,
        *,
        name: str = "list",
        key: str | None = None,
        key_type: type[int] | type[str] = str,
    ) -> click.Command:
        @paging
        def page(
            inv: "Invocation", limit: int | None, cursor: str | None, **values: str | int | None
        ) -> None:
            inv.page(path, limit, cursor, values.get(key) if key else None)

        if key:
            page = click.argument(key, type=key_type, required=False)(page)
        return self.command(name, help=help_text)(page)

    def item_command(
        self,
        method: Literal["GET", "DELETE"],
        path: str,
        key: str,
        help_text: str,
        *,
        key_type: type[int] | type[str] = int,
    ) -> click.Command:
        @self.command(method.lower(), help=help_text)
        @click.argument(key, type=key_type)
        @common
        def item(inv: "Invocation", **values: str | int) -> None:
            result = inv.send(method, f"{path}/{segment(values[key])}")
            inv.show(result, no_content=method == "DELETE")

        return item


class Entity(BaseModel):
    type: Literal["block", "relation"]
    id: int


def entity(value: str, *, block_only: bool = False) -> Entity:
    kind, separator, identity = value.partition(":")
    if not separator:
        raise click.BadParameter("使用 block:<id> 或 relation:<id>")
    result = Entity.model_validate({"type": kind, "id": identity})
    if block_only and result.type != "block":
        raise click.BadParameter("此操作需要 block:<id>")
    return result


def segment(value: str | int) -> str:
    return quote(str(value), safe="")


def duration(value: str) -> float:
    suffix = value[-1:] if value[-1:].isalpha() else ""
    scale = {"": 1, "s": 1, "m": 60, "h": 3600}
    try:
        result = float(value[:-1] if suffix else value) * scale[suffix]
        if not 0 < result < float("inf"):
            raise ValueError
        return result
    except (ValueError, KeyError) as error:
        raise click.BadParameter("使用正数秒，或 30s / 2m / 1h") from error


class Invocation:
    def __init__(self):
        self.connection_name: str | None = None
        self.connections_file: Path | None = None
        self.output = Output()
        self.schema = False
        self.input_file: Path | None = None
        self.input_json: str | None = None
        self._client: CoreRESTClient | None = None

    @property
    def local_file(self) -> Path:
        return connection.file_path(self.connections_file)

    def selected_connection(self) -> connection.Connection:
        _, selected = connection.select(connection.load(self.local_file), self.connection_name)
        return selected

    @property
    def client(self) -> CoreRESTClient:
        if self._client is None:
            self._client = CoreRESTClient(self.selected_connection())
        return self._client

    def close(self) -> None:
        if self._client:
            self._client.close()

    def send(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: Any = None,
        timeout: float | None = None,
        strip: tuple[str, ...] = (),
        selectors: dict[str, str] | None = None,
    ) -> Any:
        try:
            return self.client.request(method, path, params=params, body=body, timeout=timeout)
        except CommandError as error:
            if error.status == 422 and isinstance(error.detail, list):
                for issue in error.detail:
                    match issue:
                        case {"loc": ["body", *loc]}:
                            if loc[: len(strip)] == list(strip):
                                loc = loc[len(strip) :]
                            if selectors and loc and isinstance(loc[0], str):
                                loc[0] = selectors.get(loc[0], loc[0])
                            issue["loc"] = loc
            raise

    def body(self) -> dict[str, object]:
        """Read only on execution; --schema must leave files and stdin untouched."""
        text: str | bytes | None = self.input_json
        if path := self.input_file:
            if text is not None:
                raise click.UsageError("--input 与 --input-json 不能同时使用")
            text = sys.stdin.read() if str(path) == "-" else path.read_bytes()
        return {} if text is None else TypeAdapter(dict[str, object]).validate_json(text)

    def submit(
        self,
        method: Literal["POST", "PATCH"],
        route: str,
        *,
        ids: dict[str, int] | None = None,
        owner: Callable[[], tuple[str, dict]] | None = None,
        **fixed: tuple[str, object],
    ) -> None:
        """One REST input. CLI selectors own their fields in both schema and request."""
        if self.schema:
            field = owner() if owner else None
            schema = request_schema(self.client, route, method, omit=tuple(fixed))
            return self.show(nested(schema, *field) if field else schema)
        body = self.body()
        selectors = {}
        for key, (label, value) in fixed.items():
            selectors[key] = label
            body[key] = value
        self.show(self.send(method, route.format(**(ids or {})), body=body, selectors=selectors))

    def page(
        self, path: str, limit: int | None, cursor: str | None, identity: str | int | None = None
    ) -> None:
        if identity is not None and identity != "":
            path += "/" + segment(identity)
        self.show(self.send("GET", path, params={"limit": limit, "cursor": cursor}))

    def show(self, value: Any, *, no_content: bool = False, partial_failure: bool = False) -> None:
        self.output.emit(value, no_content=no_content)
        if partial_failure:
            raise CommandError("结果中存在逐项错误；成功项已保留")


def _option(ctx: click.Context, parameter: click.Parameter, value: Any) -> Any:
    invocation = ctx.ensure_object(Invocation)
    if value is not None:
        if parameter.name == "json_mode":
            invocation.output.json_mode = value
        elif parameter.name == "output_dir":
            invocation.output.directory = value
        else:
            setattr(invocation, parameter.name, value)
    return value


_invocation_option = partial(click.option, callback=_option, expose_value=False)


def common[**P, R](
    callback: Callable[Concatenate[Invocation, P], R],
) -> Callable[P, R]:
    function = click.pass_obj(callback)
    function = _invocation_option("--connection", "connection_name", help="本次使用的本机连接名")(
        function
    )
    function = _invocation_option(
        "--connections-file", type=click.Path(path_type=Path), help="替换连接配置文件"
    )(function)
    function = _invocation_option(
        "--output-dir", type=click.Path(path_type=Path), help="保存完整结果，返回入口文件"
    )(function)
    return _invocation_option(
        "--json", "json_mode", is_flag=True, default=None, is_eager=True, help="完整紧凑 JSON"
    )(function)


def input_options[**P, R](
    callback: Callable[Concatenate[Invocation, P], R],
) -> Callable[P, R]:
    function = _invocation_option(
        "--schema", is_flag=True, help="只查询输入 JSON Schema，不执行操作"
    )(common(callback))
    function = _invocation_option("--input-json", help="直接提供 JSON 对象")(function)
    return _invocation_option(
        "--input", "input_file", type=click.Path(path_type=Path), help="JSON 文件，- 表示 stdin"
    )(function)


def paging[**P, R](
    callback: Callable[Concatenate[Invocation, P], R],
) -> Callable[P, R]:
    function = common(callback)
    function = click.option("--cursor", help="前一页返回的 next_cursor；保留相同过滤条件")(function)
    return click.option(
        "--limit", type=click.IntRange(min=1), help="本次最多返回多少项；不自动翻页"
    )(function)


def create_command(kind: Literal["job", "source", "sink"], help_text: str) -> Command:
    path = f"/{kind}s"
    field = "parameters" if kind == "job" else "config"

    @click.command("create", cls=Command, help=help_text)
    @click.option("--type", "type_id", required=True)
    @input_options
    def create(inv: Invocation, type_id: str) -> None:
        def contract() -> tuple[str, dict]:
            owner = inv.send("GET", f"/{kind}-types/{segment(type_id)}")
            return field, owner[f"{field}_schema"]

        inv.submit("POST", path, owner=contract, type=("--type", type_id))

    return create
