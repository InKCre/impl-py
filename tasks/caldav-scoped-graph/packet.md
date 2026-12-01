# CalDAV 按请求范围读取图

[#232](https://github.com/InKCre/impl-py/issues/232) 的目标是减少普通 DAV 请求从 PostgreSQL 读取的数据。协议回归和基准使用独占 PostgreSQL 17。iPad 客户端的发现验收由独立任务负责。

## 设计决定

Core 在现有 Graph Unit of Work 内按 inline JSON 字段和成员关系选择 Block。CalDAV 继续定义路径、成员身份和内容组合。新 wheel 声明 Host SDK 0.3.9，发布前先升级 Core。此次无需数据库迁移。

集合元数据、单资源与 multiget 按路径读取。同步 token 仍依赖整个目标集合的内容。通过条件检查后的 DAV 成员写入会加载受影响集合，以保留 UID 唯一性和 RELATED-TO 的重新解析，跨集合 MOVE 涉及来源与目标。启动旧记录提升仍读取整图。

## 复跑

按[独占 PostgreSQL 回归](../../docs/40-deployment/development-environment.md#独占-postgresql-回归)迁移独立的空数据库。将测试角色连接填入 `INKCRE_TEST_DATABASE_URL`。脚本会为合成测试账号写入扩展配置，并在测量时经 loopback 代理连接 PostgreSQL。

```bash
export INKCRE_ENV_FILE='' OBSRV__LOGGING_BACKEND=none SKIP_EXTENSION_START=1
export JWT_SECRET='test-only-jwt-secret-at-least-32-bytes' PYTHONHASHSEED=0
mkdir -p .runtime/caldav-benchmark/base
git archive b987d34 | tar -x -C .runtime/caldav-benchmark/base
pdm run python tasks/caldav-scoped-graph/benchmark.py --seed
pdm run python tasks/caldav-scoped-graph/benchmark.py --source .runtime/caldav-benchmark/base
pdm run python tasks/caldav-scoped-graph/benchmark.py
```

两个版本使用同一份 5,000 对象合成数据，按 2,400、1,100、800、600、100 分入五个集合。请求经过 FastAPI 扩展路由、Basic 认证、Radicale 和 PostgreSQL。避开种数据和预热，串行记录每种请求三次的中位数、PostgreSQL 服务端发出的协议字节和 DataRow，以及 HTTP 响应摘要。HTTP 由 Starlette TestClient 送入 ASGI，数据库字节通过本机 TCP 转发读取。基准不计部署网关或 TLS。
