# Database Migrations

> Applies to `migrations/` and its revision integrity baseline.

生成、审阅、摘要登记和验证顺序见[迁移作者指南](README.md)。历史 migration 也使用已发布的兼容导入。保护清单已接纳的 revision 不能改写、删除、重排或重新生成。

- 集群角色和口令由运行环境配置；Alembic revision 不创建集群级角色，不嵌入凭据，不依赖 App 启动、模型服务、日志或客户端配置。
- 发布只应用已登记的 revision。需要 schema 收敛时保留现有数据并追加迁移。
- 净化操作只可作用于精确匹配且受保护条件约束的 `preview-base`；生产、普通 PR Preview 及发布数据库均不适用。见 [Neon 分支](../docs/40-deployment/neon.md#branching-workflow)。
