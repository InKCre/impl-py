import click

from .. import upgrade as lifecycle
from ..command import Group, Invocation, common, input_options, load_input, paging, segment
from ..control import control, extension_http
from ..errors import CommandError
from ..http import AsyncCoreRESTClient
from ..schema import partial


def route(coordinate: str) -> str:
    namespace, separator, name = coordinate.partition("/")
    if not separator or not namespace or not name or "/" in name:
        raise click.BadParameter("Extension 使用 namespace/name coordinate")
    return "/extensions/" + segment(namespace) + "/" + segment(name)


@click.group(cls=Group)
def extension():
    """管理 Peer 的 Extension 选择、配置和启停；发布由 Extension 交付流程负责。"""


@extension.command("list", help="列出共享 Extension 身份与配置；Peer 运行状态见 status。")
@paging
@common
@click.pass_obj
@extension_http
async def list_extensions(
    inv: Invocation, client: AsyncCoreRESTClient, limit: int | None, cursor: str | None
):
    inv.show(await control(client, "GET", "/extensions", params={"limit": limit, "cursor": cursor}))


@extension.command()
@click.argument("coordinate")
@common
@click.pass_obj
@extension_http
async def get(inv: Invocation, client: AsyncCoreRESTClient, coordinate):
    """读取共享 Extension 身份与配置；不代表任一 Peer 已启用。"""
    inv.show(await control(client, "GET", route(coordinate)))


@extension.command()
@click.argument("coordinate", required=False)
@click.option("--peer", help="目标 Peer，使用此选项时需指定扩展")
@common
@click.pass_obj
@extension_http
async def status(inv: Invocation, client: AsyncCoreRESTClient, coordinate, peer):
    """读取目标 Peer 的选择、运行版本、配置 schema 与重启状态。"""
    if peer is not None and coordinate is None:
        raise click.UsageError("--peer 需要指定 Extension coordinate")
    inv.show(
        await lifecycle.status(client, route(coordinate) if coordinate else "", coordinate, peer)
    )


@extension.command()
@click.argument("coordinate")
@click.option("--distribution", required=True, type=click.Choice(["python", "module_federation"]))
@click.option("--version", required=True, help="准确的已发布版本，不解析 latest")
@click.option("--source-repository", help="GitHub 发布者仓库地址")
@click.option("--registry", is_flag=True, help="使用配置的 Registry 作为来源")
@click.option("--peer", help="选择的目标 Peer；省略时为接入 Peer")
@common
@click.pass_obj
@extension_http
async def select(
    inv: Invocation,
    client: AsyncCoreRESTClient,
    coordinate,
    distribution,
    version,
    source_repository,
    registry,
    peer,
):
    """为目标 Peer 选择准确 Distribution/版本；不隐式启用。"""
    if registry and source_repository is not None:
        raise click.UsageError("--registry 与 --source-repository 只能使用其中一项")
    body = {"distribution": distribution, "version": version}
    if registry or source_repository is not None:
        body["source_repository"] = source_repository
    inv.show(
        await control(
            client,
            "POST",
            route(coordinate) + "/selection",
            params={"route_to_peer": peer},
            body=body,
        )
    )


@extension.command()
@click.argument("coordinate")
@click.option("--peer", help="取消选择的目标 Peer；省略时为接入 Peer")
@common
@click.pass_obj
@extension_http
async def unselect(inv: Invocation, client: AsyncCoreRESTClient, coordinate, peer):
    """取消已禁用 Peer 的选择；保留共享 Extension 配置和信息。"""
    inv.show(
        await control(
            client, "DELETE", route(coordinate) + "/selection", params={"route_to_peer": peer}
        )
    )


@extension.command()
@click.argument("coordinate")
@click.option("--peer", help="启用意图的目标 Peer；省略时为接入 Peer")
@common
@click.pass_obj
@extension_http
async def enable(inv: Invocation, client: AsyncCoreRESTClient, coordinate, peer):
    """在指定或当前 Peer 启用 Extension。"""
    inv.show(await lifecycle.enable(client, route(coordinate), coordinate, peer))


@extension.command()
@click.argument("coordinate")
@click.option("--peer", help="禁用意图的目标 Peer；省略时为接入 Peer")
@common
@click.pass_obj
@extension_http
async def disable(inv: Invocation, client: AsyncCoreRESTClient, coordinate, peer):
    """在指定或当前 Peer 禁用 Extension。"""
    inv.show(
        await control(
            client, "POST", route(coordinate) + "/disable", params={"route_to_peer": peer}
        )
    )


@extension.command()
@click.argument("coordinate")
@click.option("--version", required=True, help="目标的准确已发布版本")
@click.option("--source-repository", help="GitHub 发布者仓库地址；省略时沿用当前来源")
@click.option("--registry", is_flag=True, help="改用配置的 Registry 作为来源")
@click.option("--peer", help="目标 Peer；省略时为接入 Peer")
@click.option(
    "--timeout-seconds",
    type=click.IntRange(min=1),
    default=300,
    show_default=True,
    help="整个升级的等待上限",
)
@common
@click.pass_obj
@extension_http
async def upgrade(
    inv: Invocation,
    client: AsyncCoreRESTClient,
    coordinate,
    version,
    source_repository,
    registry,
    peer,
    timeout_seconds,
):
    """把已选择的 Extension 升级到指定版本，并等过 Peer 运行时重载。

    原来启用时依次停用、选择、启用，并等到目标版本运行；原来未启用时只选择。
    版本与来源已一致时不做修改。期间该 Extension 会暂时不可用。
    """
    if registry and source_repository is not None:
        raise click.UsageError("--registry 与 --source-repository 只能使用其中一项")
    inv.show(
        await lifecycle.Upgrade(
            inv,
            client,
            route(coordinate),
            coordinate,
            version,
            source_repository=source_repository,
            registry=registry,
            peer=peer,
            budget=timeout_seconds,
        ).run()
    )


@extension.group()
def config():
    """读写 Extension 的持久配置，不要求先启用。"""


@config.command("get")
@click.argument("coordinate")
@common
@click.pass_obj
@extension_http
async def get_config(inv: Invocation, client: AsyncCoreRESTClient, coordinate):
    """从安装记录读取 config；不调用业务 schema 验证。"""
    inv.show((await control(client, "GET", route(coordinate)))["config"])


async def config_schema(client: AsyncCoreRESTClient, coordinate: str) -> dict:
    result = await lifecycle.status(client, route(coordinate), coordinate)
    selected = lifecycle.status_row(result, coordinate)
    contract = selected["config_schema"] if selected else None
    if contract is None:
        raise CommandError("接入 Peer 尚未发布该 Extension 的配置 schema；请在选择并启用后重新发现")
    return contract


@config.command("replace")
@click.argument("coordinate")
@input_options
@common
@click.pass_obj
@extension_http
async def replace_config(
    inv: Invocation, client: AsyncCoreRESTClient, coordinate, schema, input_file, input_json
):
    """完整替换 Extension config。"""
    if schema:
        return inv.show(await config_schema(client, coordinate))
    inv.show(
        await control(
            client, "PUT", route(coordinate) + "/config", body=load_input(input_file, input_json)
        )
    )


@config.command("update")
@click.argument("coordinate")
@input_options
@common
@click.pass_obj
@extension_http
async def update_config(
    inv: Invocation, client: AsyncCoreRESTClient, coordinate, schema, input_file, input_json
):
    """更新提交的 config 字段。"""
    if schema:
        return inv.show(partial(await config_schema(client, coordinate)))
    inv.show(
        await control(
            client, "PATCH", route(coordinate) + "/config", body=load_input(input_file, input_json)
        )
    )
