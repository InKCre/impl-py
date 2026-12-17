# 隔离开发与验收

## 启动与识别 Core

按[贡献入口](../../CONTRIBUTING.md#development-setup)准备当前工作树，使用 SVC 1!1.0.0 的 schema 5 声明。

```bash
svc dev ensure database --repo . --json
pdm run dev:database status
```

状态报告显示当前工作树和提交、实际构建的 Core 来源、数据库 provider 与配置来源、Core 和 PostgREST 的访问地址以及停止命令。默认使用本机 Docker Compose。SSH 机器在当前工作树的 `svc.local.json` 中配置 `dev.resources.database.actions.ensure.env`，设置 `INKCRE_DATABASE_PROVIDER=ssh`、`INKCRE_DATABASE_SSH_TARGET`，Docker 不在远端 PATH 时设置 `INKCRE_DATABASE_SSH_DOCKER_BIN`。本机覆盖使用 schema 5。停止操作同时删除该实例的开发数据库卷，只在实例可以丢弃时执行。

## 跨仓消费者

在 Web 工作树运行 `pnpm dev --core-source <Python 工作树>`，用启动报告核对 Web 和 Core 各自的工作树、实例及实际 Core 提交。从一个消费者写入，再由另一个消费者读回。自动化验收复用 Web 工作树的 `pnpm test:e2e:core <Python 工作树>`，与 Python CI 的浏览器消费者入口相同。真实第三方与凭据使用已有授权的 [Preview](heroku.md#pull-request-previews) 或指定自部署。

<a id="shared-runtime-boundary-diagnostics"></a>
## 独占 PostgreSQL 回归

为回归使用一个可独占丢弃的数据库。使用工作树实例时，从状态报告指定的同一运行目录读取实际 PostgreSQL 端口和凭据文件。将运行角色连接设为 `INKCRE_TEST_DATABASE_URL`，将有建库权限的迁移角色连接设为 `MIGRATION_DATABASE_URL`，运行 `pdm run test:database`。命令先显示两个连接的目标，再报告用例及跳过原因。工作树共享的长期开发库应继续用于联调。

语义检索和 Organization 的真实服务场景分别用 `pdm run test:acceptance` 和 `pdm run test:organization-acceptance`。验收记录包含实际执行用例、运行身份和跳过原因。
