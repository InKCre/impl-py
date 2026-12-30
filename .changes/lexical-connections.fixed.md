合并 MCP 文本索引状态查询，避免单次请求同时借用大量数据库连接。可用 DATABASE_POOL_LIMIT 为每个 Core 进程限制池内连接数。
