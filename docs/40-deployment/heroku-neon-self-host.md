# Heroku 与 Neon 自部署

在自己的 fork 手动运行 [Deploy self-hosted InKCre to Heroku](../../.github/workflows/self-host-heroku-neon.yml)。它从所选分支构建制品，在 Neon **默认分支**处理数据库，并在 Heroku 创建或更新两个应用。它不会从其他部署导入资料。

- 在仓库变量中设置 `NEON_PROJECT_ID` 和 `HEROKU_APP_PREFIX`。两个应用名分别加 `-core` 和 `-postgrest` 后缀。已有应用的部署标识必须匹配目标 Neon 项目。
- 在仓库 Secrets 中设置 `HEROKU_API_KEY`、`NEON_API_KEY`、`CORE_DATABASE_PASSWORD`、`POSTGREST_DATABASE_PASSWORD` 和 `JWT_SECRET`。后面三项各至少 32 个字符。既有部署应核对并沿用对应的凭据。
- 先确认默认分支是空库，或已经停掉包括其他 Peer 在内的所有写入者并备份数据，再勾选 `database_change_confirmed`。工作流另行检查两个应用是否已停止。失败时按作业记录核对数据库迁移和服务版本后再决定如何恢复。

执行完成后，用已获准的连接确认应用地址和实际资料。另见[数据库恢复](database-contract.md)与[对外 MCP](mcp-sink.md)。
