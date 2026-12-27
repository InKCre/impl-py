from pathlib import Path
from typing import Literal

import click

from ..command import (
    Group,
    Invocation,
    create_command,
    input_options,
    load_input,
    segment,
)
from ..errors import CommandError
from ..schema import nested, request_schema


@click.group(cls=Group)
def source():
    """管理 Source，或派发 ordinary / backfill collect Job。"""


types = source.list_command(
    "/source-types",
    "发现 deployment 的 Source type；不等于接入 Peer 都可执行。",
    name="types",
    key="type_id",
)

list_sources = source.list_command("/sources", "列出 Source 配置。")

get = source.item_command("GET", "/sources", "source_id", "读取 Source 记录。")


create = create_command(
    "source", "创建 Source；输入为 nickname/storage/config，不包含 type 或数据库字段。"
)
source.add_command(create)


def source_type(inv: Invocation, source_id: int) -> dict:
    record = inv.send("GET", f"/sources/{source_id}")
    return inv.send("GET", "/source-types/" + segment(record["type"]))


@source.command()
@click.argument("source_id", type=int)
@input_options
def update(inv: Invocation, source_id, schema, input_file, input_json):
    """只改提交的字段；提供 config 时完整替换该 config。"""
    if schema:
        return inv.show(
            nested(
                request_schema(inv.client, "/sources/{source_id}", "PATCH"),
                "config",
                source_type(inv, source_id)["config_schema"],
            )
        )
    inv.show(inv.send("PATCH", f"/sources/{source_id}", body=load_input(input_file, input_json)))


delete = source.item_command(
    "DELETE", "/sources", "source_id", "删除 Source 配置；已收集的图不随之删除。"
)


def _collection(name: Literal["collect", "backfill"], help_text: str) -> click.Command:
    @source.command(name, help=help_text)
    @click.argument("source_id", type=int)
    @click.option("--timeout-seconds", type=click.IntRange(min=1))
    @input_options
    def submit(
        inv: Invocation,
        source_id: int,
        timeout_seconds: int | None,
        schema: bool,
        input_file: Path | None,
        input_json: str | None,
    ) -> None:
        if schema:
            contract = source_type(inv, source_id)[f"{name}_config_schema"]
            if name == "backfill" and contract is None:
                raise CommandError("此 Source type 不支持 backfill")
            return inv.show(contract)
        inv.show(
            inv.send(
                "POST",
                f"/sources/{source_id}/{name}",
                params={"timeout_seconds": timeout_seconds},
                body=load_input(input_file, input_json),
            )
        )

    return submit


collect = _collection("collect", "派发普通收集 Job；JSON 是该 Source 的 collect config。")
backfill = _collection("backfill", "派发指定历史边界的收集 Job；不改变 ordinary collect 范围。")
