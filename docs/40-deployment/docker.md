# Docker

## Artifact Contract

从仓库的 [`Dockerfile`](../../Dockerfile) 构建 `service` 获取 provider-neutral Python App 镜像。Dockerfile 和根 [`pdm.lock`](../../pdm.lock)定义精确环境、依赖与内容。标准镜像以非 root 身份运行并提供可写的 Core Python 环境，Extension wheel 通过 [Host 恢复与环境应用](first-party-extension-distribution.md#环境应用与冷启动)加载。

默认命令 `python scripts/container.py web` 先监听 `0.0.0.0:$PORT`，默认端口为 8000。Web 进程在等待数据库及恢复精确启用的 wheel 期间提供健康响应。环境准备完成后，新解释器接管同一监听端口并启动完整 Peer。显式 [数据库 lifecycle](database-contract.md)走同一[命令入口](../../scripts/container.py)的 `db` 子命令。Heroku 使用 `heroku-release` 作为无操作 guard，将数据库 owner URL 限制在受保护 GitHub job。独立的 [`Dockerfile.postgrest`](../../Dockerfile.postgrest)只封装 PostgREST 的动态 `$PORT`；静态 shell、PostgREST 版本和 digest 由 Dockerfile 声明。

## Local candidate image

在 Python 工作树运行 `pdm run core:candidate`，按正式制品的 schema-bearing 路径构建候选。构建快照包含已跟踪的工作树改动及暂存新增项；若发现会漏进制品的未跟踪源码，命令列出文件并停止。stdout 的 JSON receipt 标识不可变镜像、Docker daemon、源码快照和内嵌数据库合同，构建日志写 stderr。存在未提交改动时，源码标识是本机 Git 快照对象。

[候选构建脚本](../../scripts/automation/runtime_artifact.sh)管理并释放自己的 schema 导出数据库和网络，保留选定 daemon 上的候选镜像。可从 impl-ts 运行 `pnpm test:e2e:core <path-to-impl-py-worktree>` 在同一命令内构建并从消费者验证。

## Local Compose

先按[开发环境](development-environment.md#local-startup)确认 SVC 能读取当前工作树的声明，再执行 `svc dev ensure database --repo . --json`。支持直接使用本机 Docker 的场合，从仓库运行 `docker compose up --build`。[`docker-compose.yml`](../../docker-compose.yml)拥有 PostgreSQL、一次性 init、Python App 和 PostgREST 的服务定义、开发凭据与端口。使用具体 project 名隔离不同 checkout 的网络和 volume，端口可覆盖：

```bash
INKCRE_COMPOSE_PROJECT_NAME=inkcre-agent-a \
POSTGRES_PORT=55432 CORE_PORT=58000 POSTGREST_PORT=53000 \
docker compose up --build
```

确认专属数据可删除后，用 `docker compose -p inkcre-agent-a down --volumes` 回收该 project。机器没有本地 Docker daemon 时，SVC 可以通过本机配置选择[远端 Compose provider](../../scripts/dev_database_provider.py)，仍运行同一 Compose 文件并管理实例端口与清理。生产使用受保护的 runtime 凭据。

## Health Semantics

`/livez` 只观察进程。`/readyz` 需要已迁移数据库和完成的 runtime bootstrap。Compose 用 liveness 标记进程健康。启动期间业务路由和 readiness 返回 503，readiness 报告已观察到的数据库与运行状态。健康探测为只读。

## CI Evidence

涉及共享数据库交付路径时，[PR CI](../../.github/workflows/ci.yml)让 Web 与 WebExt 消费精确 Core PR head。[浏览器消费者 pin](../../release/browser-consumer.ref)选择 TypeScript 提交；跨仓协调改动应更新此 pin。以作业摘要中的两方提交为证据，后续 TypeScript 提交需用新 pin 验证。


[PR CI](../../.github/workflows/ci.yml)拥有 fresh database 验证与 schema 恢复检查，使用隔离本地容器并验证 JWT 与动态端口行为。受保护主线的[制品发布](../../.github/workflows/artifact-publish.yml)独立生成并验证同一次构建的 schema 证据，与服务镜像一同交付。标签和 digest 由发布作业记录。官方 Demo 从精确镜像转运至 Heroku。正式发行从 Version PR 合入提交的制品发布固定版本，并更新所选渠道，默认 `stable`。详见 [Heroku 常规交付](heroku.md#canonical-production)。扩展 wheel 独立走[发布流程](first-party-extension-distribution.md#第一方-wheel-交付)。
