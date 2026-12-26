# 隔离开发与验收

## 启动与识别 Core

按[贡献入口](../../CONTRIBUTING.md#development-setup)准备当前工作树，使用 SVC schema 6 声明。

```bash
svc dev start database --workspace .
pdm run dev:database status
```

状态报告显示当前工作树和提交、实际构建的 Core 来源、数据库 provider 与配置来源、Core 和 PostgREST 的访问地址以及停止命令。默认使用本机 Docker Compose。SSH 机器在主工作树或当前工作树的 `.svc.env.local` 中设置 `INKCRE_DATABASE_PROVIDER=ssh` 与 `INKCRE_DATABASE_SSH_TARGET`（主工作树的 `.svc.env.local` 会自动被 linked worktree 继承，当前工作树的同名文件可按需覆盖）；仅当远端 `docker` 不在默认 `PATH` 中时才设置 `INKCRE_DATABASE_SSH_DOCKER_BIN`。停止操作（`svc dev stop database --workspace .`）同时删除该实例的开发数据库卷，只在实例可以丢弃时执行。

## 跨仓消费者

在 Web 工作树运行 `pnpm dev --core-source <Python 工作树>`，用启动报告核对 Web 和 Core 各自的工作树、实例及实际 Core 提交。从一个消费者写入，再由另一个消费者读回。自动化验收复用 Web 工作树的 `pnpm test:e2e:core <Python 工作树>`，与 Python CI 的浏览器消费者入口相同。真实第三方与凭据使用已有授权的 [Preview](heroku.md#pull-request-previews) 或指定自部署。

<a id="shared-runtime-boundary-diagnostics"></a>
## 独占 PostgreSQL 回归

为回归使用一个可独占丢弃的数据库。使用工作树实例时，从状态报告指定的同一运行目录读取实际 PostgreSQL 端口和凭据文件。将运行角色连接设为 `INKCRE_TEST_DATABASE_URL`，将有建库权限的迁移角色连接设为 `MIGRATION_DATABASE_URL`，运行 `pdm run test:database`。命令先显示两个连接的目标，再报告用例及跳过原因。工作树共享的长期开发库应继续用于联调。

需要跨事务核对写入的用例可同时标记 `pytest.mark.database` 和 `pytest.mark.usefixtures("empty_graph")`。[empty_graph](../../tests/conftest.py) 在每个用例前后清空块、存储内容和任务，连带清空关系、来源、定时任务及相关索引。此类用例独占数据库，同一库内串行运行。用 `seed_record` 插入的前置记录和 `create_storage`、`create_model` 创建的目标只回收本次新增的行。清空图后，按插入顺序的逆序逐条删除，避免留下外键引用。验证删除、回滚或共享引用时，在测试正文中执行操作并读回结果，避免依赖清理顺序。

语义检索和 Organization 的真实服务场景分别用 `pdm run test:acceptance` 和 `pdm run test:organization-acceptance`。语义检索验收会把整张图中可投影的内容交给模型，请使用空的独占测试库。若已有 Block，真实模型用例会在采集和请求模型前停止。验收记录包含实际执行用例、运行身份和跳过原因。
