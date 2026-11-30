# Development Environment

先决定要启动哪部分：与另一仓库的 Web App 或原生 Peer 联调，需要同一套数据库、PostgREST 和 Python Peer。手上已有已初始化的数据库，只想迭代 Python 服务时，可以单独运行 App。

<a id="local-requirements"></a>
<a id="local-startup"></a>
## 为联调启动完整运行环境

先完成[工作树依赖安装](../../CONTRIBUTING.md#development-setup)。确认 SVC 能读取这个 checkout 的[运行声明](../../svc.json)，再让它创建或收敛环境：

```bash
svc status . --json
svc dev ensure database --repo . --json
svc dev status database --repo . --json
```

目标虽名为 `database`，实际启动 [Compose 中的全套服务](../../docker-compose.yml)。`init` 完成开发库初始化后，Core 和 PostgREST 分别以各自的运行角色连接。成功后直接使用返回的端点；整套环境已经有了 Python Peer。

如果第一步报告 `Unsupported svc.json schema`，CLI 还没进入 provider 探测。使用支持该 checkout 声明的 SVC 和同代本机覆盖，或选择已完成配套迁移的工作树。本机提供者、配置位置和已验证的诊断方式见 checkout 自己的 `AGENTS.local.md`。若使用自己的本地 Docker，可按[直接 Compose](docker.md#local-compose)单独启动；手动栈不产生 SVC 工作树 profile。

提交的声明选择可移植的默认 provider，忽略的 `svc.local.json` 可以选择 SSH 目标及远端 Docker 可执行文件。新工作树不会通过 Git 继承忽略文件。SSH 模式下容器端口发布在远端 loopback，工作树自己的隧道映射到本机 loopback。长工作树路径使用控制 socket 所在目录和短 socket 名。

<a id="shared-runtime-boundary-diagnostics"></a>
## 让另一个 Peer 接入同一信息库

1. 从**拥有运行环境的 impl-py 工作树**运行 `svc dev identity --repo . --json`，取 `workspace.instance`。进入该树的 `.runtime/database/<instance>/`。
2. 用 `profile.json` 取得 Core、PostgREST 地址、Peer 身份与数据库合同。用 `runtime.json` 核对 owner、实例、Compose project、daemon、转发端口与源码指纹，用 `readiness.json` 核对实际就绪结果。共享 SSH 别名、端口、合同版本中的任意一项都不足以定位这个工作树。凭据在同目录的 `credential.json`，只在授权的目标使用，不输出原值。
3. 让另一仓的 App 附着到这个 profile，并从实际消费者读回一项已知数据或观察一次所测操作。检查特定制品的行为时，还要核对 `source_revision` 和 `core_image`；相容的迁移 head 与合同允许不同制品互操作。

本地 owner 将 Core 地址写入该 Peer 的 `config.http_public_base_url`，等到本地所需能力指向这个地址且数据库租约有效再返回。确切探测条件见[本地运行时](../../scripts/dev_database.py)；[部署后的能力探测](../../scripts/configure_peer_runtime.py)有自己的范围。附着者只核对，不代写公告或管理 owner 的卷。

<a id="required-environment-variables"></a>
## 在已有数据库上单独运行 Python

从 [`.env.example`](../../.env.example) 创建本工作树的 `.env`，填入目标库的运行角色 `DATABASE_URL`、`JWT_SECRET` 和所需 Peer 身份，然后运行 `pdm run dev`。同库的两个独立 Peer 应选择不同身份。用 `/livez` 看进程，用 `/readyz` 看数据库和应用初始化。环境键、默认值和校验见 [App 设置](../../app/settings.py)。让应用读取 dotenv；其中的值可能含 shell 元字符。

AI Provider 的凭据和 base URL 由数据库中该 Provider 的配置拥有。运行真实模型的专项验收另有显式输入，见[语义检索](../30-unit-tdd/semantic-retrieval.md)。开发、隔离业务回归和 Preview 的选择见[验证改动](../../CONTRIBUTING.md#验证改动)。

<a id="stopping-the-development-runtime"></a>
<a id="bounded-runtime-cleanup"></a>
## 收回自己的临时环境

确认该工作树拥有此资源且任务已允许删除开发数据，再运行 `svc dev stop database --repo <owning-worktree> --json`。它按已记录的 provider 删除同一 Compose project 的容器、网络和**数据卷**，关闭 SSH 隧道并删除描述与凭据。准备移除这样的工作树时先处理其运行资源。探测不一致应先核对实例和 provider。需要重置开发数据时，`reset` 另受数据库 development 标记和显式确认保护。见[生命周期](database-contract.md#lifecycle)。

<a id="database-branch-workflow-in-ci"></a>
<a id="migration-commands"></a>
## 使用 Preview 或变更数据库

受信 PR 的 Neon 子分支来自已净化的 `preview-base`。应用交付负责初始化候选并探测就绪，分支身份、保留状态与清理见 [Neon 分支](neon.md#branching-workflow)和 [Heroku Preview](heroku.md#pull-request-previews)。生成和登记迁移见[迁移作者指南](../../migrations/README.md)。开发基线的 Peer 名称变化可以用 `pdm run db:seed-dev` 收敛既有 seed 行，保留其 UUID 和其他 Peer。

## 独占 PostgreSQL 回归

先用 [CI 的方式](../../.github/workflows/ci.yml)准备可丢弃的 pgvector 环境并运行 `pdm run db:init --profile development`。运行 `pdm run test:database` 时，必须同时提供同一集群的 `INKCRE_TEST_DATABASE_URL`（`inkcre_core`）与可建库的迁移角色 `MIGRATION_DATABASE_URL`。缺少任一会立即失败。测试可以清空表，并为保留的历史迁移和回退场景创建临时数据库，因此不能指向共享开发库、Preview 或生产。

[执行入口](../../scripts/automation/repository_check.sh)通过 `pytest.mark.database` 选择无需真实第三方服务的用例。可追加路径聚焦，例如 `pdm run test:database tests/extensions/twitter/archive`。真实 AI、IMAP 或公开 Feed 的专项验收使用 `pytest.mark.acceptance`，从各能力的专项说明进入。根 `pdm run check` 使用 `test:offline` 排除这两类，测试进程在导入应用前禁用 dotenv。独立 CLI 在自己项目中执行 `pdm run --project cli check`。

## 用精确 Core 候选验证另一仓

要验证另一仓实际消费当前工作树构建的镜像，走[本地候选镜像](docker.md#local-candidate-image)。仅需两边共享同一份开发数据时，使用[工作树 profile](#shared-runtime-boundary-diagnostics)。

## 按需数据库性能测量

在已迁移、独占可写的环境中用 `pdm run python scripts/benchmark_database.py --nodes 100 --iterations 30 --concurrency 4` 测量真实提交和读取，可加 `--output result.json` 保存结果。固定数据库资源、网络、输入和并发，再比较两次结果。指标不含 HTTP、Resolver 或外部服务耗时。脚本按运行标识清理自己的数据，进程被强制终止可能中断清理。参数与指标见[测量脚本](../../scripts/benchmark_database.py)。
