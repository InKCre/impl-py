# Database migrations

在模型 metadata 改变后运行 `pdm run db:generate "describe the schema change"`，审阅生成的 DDL、锁、数据修复、降级和 provider 假设，再执行 `pdm run db:record`。候选生成不会升级数据库。将新 revision 与更新的[完整性清单](revision-integrity.json)一同提交。已受保护的 revision 只能追加后继，不能改写、删除或重排。

用 `pdm run check:migrations` 检查迁移图与历史；对有实际数据影响的 revision 用可丢弃的 PostgreSQL 验证。[CI](../.github/workflows/ci.yml)还会相对 PR base 检查历史。运行或部署时用 `pdm run db:migrate` 显式应用已有 revision。建角色、初始化环境和只读就绪探测见[数据库生命周期](../docs/40-deployment/database-contract.md#lifecycle)。

[迁移连接选择](settings.py)优先取 `MIGRATION_DATABASE_URL`，缺少时才取 `DATABASE_URL`。[metadata 注册](metadata.py)和 [Alembic 入口](env.py)独立于 App 启动。
