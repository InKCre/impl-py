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

## 测量结果

比较基线 `b987d34` 与候选 `732a7ba`。两版请求的 HTTP 状态、解码后的响应体摘要和返回的 ETag 一致。以下为本机独占 PostgreSQL 17、五个集合和 5,000 个对象的三次中位数。集合与对象读取同时包含认证和 principal 查询。

| 请求 | HTTP | PG 发送字节（B） | PG DataRow | 时间中位数（ms） |
| --- | ---: | ---: | ---: | ---: |
| Depth 0 集合 PROPFIND | 207 / 338 B | 37,294,967 → 1,459 | 40,015 → 6 | 34,630.6 → 10.9 |
| 单资源 GET | 200 / 3,270 B | 37,294,962 → 5,647 | 40,015 → 8 | 33,406.1 → 14.1 |
| 两资源 calendar-multiget | 207 / 7,163 B | 37,294,962 → 9,528 | 40,015 → 12 | 28,609.8 → 16.5 |
| 2,400 资源 calendar-query | 207 / 519,769 B | 37,294,967 → 8,936,395 | 40,015 → 7,206 | 19,574.5 → 6,483.0 |
| 2,400 资源初次同步 | 207 / 519,889 B | 37,294,962 → 8,936,385 | 40,015 → 7,206 | 21,585.6 → 4,125.2 |
| 过期 ETag PUT | 412 / 20 B | 37,294,986 → 6,011 | 40,015 → 9 | 50,817.7 → 28.6 |
| 有效 ETag PUT 重送 | 204 / 0 B | 37,294,975 → 8,937,708 | 40,015 → 7,207 | 51,118.8 → 8,305.1 |

完整集合查询和初次同步仍需读取该集合的全部成员。有效 ETag PUT 仅重送原内容。改变内容、提交回滚、跨集合 MOVE 和 Nextcloud 异步回写由数据库回归覆盖。


## 协议回归

共 19 项数据库回归与 3 项离线回归通过。额外的并发用例在 Radicale 开始渲染 PROPFIND 前提交一项直接图修改，验证当前请求返回原 token，下次请求看到新 token。移除事务包装可复现错误响应和未归还连接，恢复包装后两项均消失。Nextcloud 回写使用真实 Job 和隔离模拟服务。
