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

## 选择数据库连接

Core 和 Alembic 都默认读取当前目录的 `.env`。指定 `INKCRE_ENV_FILE` 可切换文件，设为空字符串可禁用文件。进程变量优先于文件中的**同名变量**。Core 使用 `DATABASE_URL`。迁移、初始化和数据库维护命令优先使用 `MIGRATION_DATABASE_URL`，未提供时才使用 `DATABASE_URL`。

如果只临时导出 `DATABASE_URL`，所选文件中的迁移地址仍会生效。切换工作树前请核对两个地址对应的主机和库名。要只用当前终端的设置，先明确配置所需连接，再运行 `INKCRE_ENV_FILE='' pdm run db:ready`。此命令只检查就绪情况。导出数据库清单和清理预览基线的工具只接受进程中的 `DATABASE_URL`。
