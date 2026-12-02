# 独立 Python SDK

使用 `inkcre-core` 直接读写已有 InKCre 信息库。从仓库执行 `pdm build`，将 `dist/` 中生成的 `inkcre_core-*.whl` 安装到消费项目。Python 版本与依赖见[项目清单](../pyproject.toml)。基础 wheel 不引入 FastAPI、服务调度器或扩展安装器。由[部署与迁移流程](../docs/40-deployment/README.md)维护 PostgreSQL schema，调用者传入该部署提供的 `postgresql+psycopg://...` 数据库连接。通过 HTTP 访问部署时，使用 [inkcre-cli](../cli/README.md) 或[普通 REST](../docs/30-unit-tdd/rest-interface.md)。

```python
from inkcre_core import Core
from inkcre_core.business.info_base import BlockService

async def read_block(database_url: str, block_id: int):
    core = Core(database_url)
    try:
        with core.bind():
            return await BlockService.get(block_id)
    finally:
        await core.aclose()
```

`Core` 构造不连接数据库或启动执行者。调用方传入数据库 URL 或借用的 `AsyncEngine`，用 [`CoreOptions`](context.py) 提供 Peer 身份、认证和调试参数。绑定按异步任务隔离，子任务继承；每次领域操作仍建立自己的短事务。A、B 实例可以并行操作不同信息库，应用切换配置不改变既有实例。关闭会收束该实例的 Job，释放自建 engine；借用 engine 的关闭权仍属于调用方。调用方应先结束自己的操作再关闭实例。

公开消费面是 `Core` / `CoreOptions`、`inkcre_core.schemas` 的模型，以及各 `inkcre_core.business` 包导出的领域入口（例如 `BlockService`、`submit_graph`）。`persistence` 和私有实现模块属于内部细节。普通读写不需要启动 Job、恢复扩展或加载 `app.settings`；需要解释内容时按需注册 Resolver，例如调用 [`register_core_resolvers()`](business/info_base/resolver/bootstrap.py) 加载内置实现。Job 的启动和轮询由调用方决定。

HTTP 路由、环境读取、调度频率、扩展安装／进程重启和 Sink 的服务挂载由 `app/` 保留。已有独立 Extension runtime 的生命周期合同保持原 owner。原 `app.business.*`、`app.schemas.*`、`libs.*`、`utils.*` 导入作为服务的兼容入口保留，历史迁移与已发布扩展仍指向同一实现；独立 wheel 只交付 `inkcre_core`，不交付这些旧服务路径。

本地边界检查：`pdm run check:core-package` [构建 wheel 并在仓库之外检查独立消费](../scripts/check_core_package.py)，`pdm run python -m pytest -q tests/test_core_context.py` 验证并行绑定与资源所有权；两者均不连接数据库，不属于端到端验收。
