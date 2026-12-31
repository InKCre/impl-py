# 数据库迁移

在仓库根目录运行。创建空修订、核对历史和登记文件都不连接数据库。

```bash
pdm run db:revision "说明这次改动"
# 编辑新修订，核对升级范围、旧数据保留和旧版兼容性
pdm run db:record
pdm run check:migrations
pdm run check:migration-history origin/main
pdm run test:database --isolated tests/migrations
```

用 `pdm run db:generate "说明这次改动"` 可以从表结构差异生成草稿。它会连接数据库。先核对[连接选择](#选择数据库连接)，只在已迁移到当前版本的专用开发库操作。逐项审查生成的 SQL，尤其是删除和重命名。

[登记和检查](../scripts/check_migration_history.py)按 Alembic 配置读取修订，检查是否只有一个起点和一个终点。登记只追加新文件的摘要。提交时一并带上修订和[完整性清单](revision-integrity.json)。PR 对照触发检查时的目标分支提交，本机对照 `origin/main` 前先确认它已更新。

- **找不到上游或有多个终点**时，核对新修订的 `down_revision` 和分支关系。用 `pdm run alembic heads` 列出终点。如需合并分支，检查两边升级的先后约束。修正后再登记，失败的校验不会改写清单。
- **已登记文件被修改或缺失**时，查 `git diff -- migrations` 和对应提交，保留已接纳的历史。新变化用追加修订交付。
- **未登记**时，先核对新增文件，再运行 `pdm run db:record`。重复执行不会刷新已有摘要。

发布只应用已登记迁移。迁移不得依赖应用进程、外部模型或第三方凭据。集群角色与部署口令由环境管理。破坏性操作在[可独占弃置的环境](../docs/40-deployment/development-environment.md#独占-postgresql-回归)复验。[运行与恢复](../docs/40-deployment/database-contract.md)

### 缺少端点的历史关系

`inkcre.relations` 允许一端为空。`feature_bindings` 只投影两端完整的关系。升级旧库请使用本版本的在线迁移入口（包括 `pdm run db:migrate` 和 `db:init`）。`migrations/env.py` 在迁移连接上只对 `f22c147a6702` 的原始回填语句补上端点条件，避免到达新修订前就失败。使用旧版本或单独重放历史 SQL 会漏掉这个条件。

`a2972297d020` 更新投影触发器。端点失效会撤下投影，补齐后再建立。原始关系保留，源扩展仍能报告缺失的内容。回退到 `d9234cb0e825` 后，对缺端点关系写入可索引内容仍会失败。

### 合并两条升级路径

`04647025001d` 接入主线的 `31284f85c9aa` 和 `a2972297d020`，自身没有 SQL 操作。从任一侧运行 `upgrade head` 只补缺少的一侧。前者增加 `inkcre.block_lexical_records.content_pending_at`，给版本仍然匹配的存储型 `core.file.v1` 记录标记待补正文。原文件名、原文和已有投影保留。启用了词法维护的 Peer 随后会读取这些文件的内容，可能产生存储流量。

官方 Demo 的自动部署遇到这次合并会停止。先按[维护流程](../docs/40-deployment/database-contract.md)核对版本和写入端，再由维护人选择人工维护。

回退到共同上游 `d9234cb0e825` 会撤销两侧的变化，去掉补检标记并恢复旧触发器。原文件和已有投影仍在。

### 自动词法维护的等待时间

`0ea079712272` 新建 `inkcre_internal.lexical_retries`。每份需要等待的资料至多一行，只有块编号、版本时间和下次尝试时间。缺解释器的存储型资料用它记下已检查过文件名。成功补齐或删除资料后清理。没有历史回填或新触发器。

在[维护窗口](../docs/40-deployment/database-contract.md)内一并迁移、给 Core 角色同步表权限，并更新内置任务目录。目录包括语义维护任务的 `automatic` 参数。只执行 Alembic 不会完成授权和目录同步，最后用 `pdm run db:ready` 核对。旧 Peer 不遵守新等待时间，升级时请先停旧写入端。

回退到 `04647025001d` 会移除等待记录。文件、已有索引与待补正文标记保留，下次维护可能提前再读文件。回到旧程序还需要按相应版本恢复内置任务目录和权限。

## 选择数据库连接

Core 和 Alembic 都默认读取当前目录的 `.env`。指定 `INKCRE_ENV_FILE` 可切换文件，设为空字符串可禁用文件。进程变量优先于文件中的**同名变量**。Core 使用 `DATABASE_URL`。迁移、初始化和数据库维护命令优先使用 `MIGRATION_DATABASE_URL`，未提供时才使用 `DATABASE_URL`。

如果只临时导出 `DATABASE_URL`，所选文件中的迁移地址仍会生效。切换工作树前请核对两个地址对应的主机和库名。要只用当前终端的设置，先明确配置所需连接，再运行 `INKCRE_ENV_FILE='' pdm run db:ready`。此命令只检查就绪情况。导出数据库清单和清理预览基线的工具只接受进程中的 `DATABASE_URL`。

## 初始化与开发库重置

用 `pdm run db --help` 查看命令，`pdm run db init --help` 查看参数。容器中使用 `python scripts/container.py db --help`。只读检查用 `pdm run db ready --profile development --json`。检查运行库时换成 `runtime`。

初始化和重置需要进程变量 `CORE_DATABASE_PASSWORD` 和 `POSTGREST_DATABASE_PASSWORD`，每项至少 32 字节。命令会设置**整个 PostgreSQL 集群**中的登录角色口令。使用独占的开发实例，另建数据库仍会共用角色。重置还要显式确认，并检查目标库已标记为 `development`。成功的重置会清空业务数据。

当前修订在同一事务中完成迁移、角色授权、内置目录和开发样本写入。重置也在该事务中清空原数据。编写新修订时保留[外部事务](https://alembic.sqlalchemy.org/en/latest/cookbook.html#sharing-a-connection-across-one-or-more-programmatic-migration-commands)，避免在修订里自行提交。需要在事务外执行的 DDL 必须单独设计和验收。

## 复现早期分支升级

仅在**新建的空测试库**准备 2026 年 8 月的分支样本时，先用 `pdm run alembic upgrade b8c1d2e3f4a5` 建好扩展分支，再升级到要复现的 `c0d1e2f3a4b5`、`77cd53ad8080` 或 `1e4c7a9b2d5f`。这时应有两个终点，继续升级到 `head` 后合并。

单独停在上述三个修订之一时，`clients` 已改名为 `peers`，另一分支的外键还要引用旧表名。主线在[合并修订](versions/3f7a9c2d5e1b_merge_extension_registry_feature_retrieval.py)才同时接纳两条分支。普通空库直接升级到 `head`。已有数据的异常库请保留原件并在副本中核实实际版本和数据，勿直接改表名或跳过修订。
