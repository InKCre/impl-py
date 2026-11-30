# 数据库异步 I/O 与事务边界

## 目标与授权

Sir 已授权全量数据库迁移及长期治理，并允许本任务自由提交、推送、创建 PR 和修改 ext-reg；已批准合并 ext-reg PR，当时的授权未包含合并 Core #105。正式 SDK release 依赖上游 main 的既有自动流程，不能通过从任务分支发布绕过该边界。

分支 `refactor/async-database-boundaries` 从 fetch 后 `origin/main`（`66ce59f`）建立，目录 `/Volumes/WorkSSD/Development/InKCre/.worktrees/core-py-async-database`。原 checkout 的其他任务修改未动。

## 范围澄清

Sir 明确先只涉及数据库相关工作。两条主线是：（1）database session 生命周期及事务边界；（2）数据库操作异步化与性能优化。全量运行时范围及长期治理意向保留，但不据此扩展为日志系统、健康检查机制或通用异步框架重构。日志和 readiness 仅其数据库访问部分列入清单；不把是否允许同步适配器作为当前需要 Human 先回答的前置问题。

## 当前状态

线性步骤 01–11 已全部实现并完成本地验收，最终业务代码为 `0585d24`。运行时业务数据库访问已原生异步化，事务由用例的短 UoW 拥有，repository 位于 `app/persistence`，route 通过 business 入口访问。旧 SessionLocal、同步 CRUD Manager 和 optional-session 过渡 API 已删除。readiness／CLI 保留线程隔离的同步 contract adapter，这是明确的最终边界。

全 runtime Ruff 数据库能力限制、AST ownership 检查及长期文档已交付；按需 benchmark 已实现并测量，无旧版对照，不声称性能提升倍数。ext-reg #38、#39 已合并并正式发布，Core 锁定 SDK 0.1.5；Host 0.2 兼容窗口已落实。

Core [PR #105](https://github.com/InKCre/impl-py/pull/105) 于 2026-09-19 合并为 `5b8dbf8`。下方保留评审前 `0585d24` 的检查与预览证据；合并状态可从默认分支核对。

[设计基线](design.md) 记录已确认原则；[线性实现计划与预演](plan.md) 拥有 01 → 11 的顺序；[迁移清单](inventory.md) 投影最终迁移状态。下方按日期保留的阶段证据描述当时状态，不代表仍有待迁移 API。

## 验证与环境状态

Sir 要求避免过度验证：全面性能测量不作为迁移前置条件或完成门槛，后续优化由实际问题驱动。保留事务正确性、完整异步调用和资源释放所需的适度验证。若现有 preview 等完整环境与工具适合，鼓励建设可复用、按需运行的 benchmark；优先 Graph 提交和批量读取，报告吞吐、延迟与错误率，不默认加入性能 CI 门禁。现已授权创建 PR；其既有 preview workflow 可能自动运行，不等于授权生产发布。

设计阶段证据来自最新 main 源码、安装的 SDK 0.1.3、SQLAlchemy 官方文档与组织治理政策；实现验证见本 packet 的逐步状态；当前版本性能测量见步骤 11，无相对旧版的性能结论。

此前已启动新 worktree 的 `svc dev ensure database`，用于隔离 PostgreSQL 基线准备；其 provider 是原机器声明的 SSH Docker，实例 `cdf5b0ff179b59f1`。实现前已定位为 SSH control socket 路径过长，用本实例专属短路径恢复转发；数据库 readiness 为 ok。未执行 reset/删除数据库命令。后续状态应检查此实例，不使用其他工作区数据库。只读共享文档已初始化到仓库固定 submodule ref，未修改 Hub 内容或引用。

## 本阶段验证结果（2026-09-17）

- `pdm run check` 通过：foundation、lock/migration integrity、format、lint、数据库 import 边界、typecheck；默认测试 14 passed / 58 skipped（需要显式数据库或外部环境的 suites 未在默认 gate 执行）。
- 使用本任务隔离 PostgreSQL，Graph、DeploymentConfig、AI、Agent、Peer 五个集成文件共 13 passed。包含 flat graph ID 映射、失败／取消回滚、Stars／GitHub 精确身份、blob/graph 原子性、hydration 与 HTTP CRUD。
- OpenAPI 重新生成后无 diff；仅原有 dict default schema warning。`git diff --check` 通过。
- Config 的旧测试断言与 main 现有合同不一致（PUT 新建 201、DELETE 204、raw read 不依赖已加载 schema）；本轮按原 route 实现修正断言，没有据此改变 HTTP 合同。
- 本阶段未做性能 benchmark、preview 部署或 SDK/wheel 发布。默认 suite 的 skips 和以上局部集成通过都不代表剩余 runtime 已迁移。

## PR 检查反馈

SDK PR #38 在 `887232a` 的完整 Registry CI 与 dependency review 已通过。Core PR 的 release-intent
检查指出 Core/GitHub fragments 缺失，已在 `830ea06` 补齐并本地通过 base-aware release check。

Portable runtime 验收暴露异步启动竞态：/livez 已 200、/readyz 暂为 503，随后日志显示 bootstrap
完成。旧脚本只等待 liveness 后立即断言 readiness；现改为对 readiness 使用 30 秒的有界 retry，
保持原有 readyz 响应和应用启动合同，不改成 liveness 即 ready。CI 使用真实镜像与 PostgreSQL 验证。


## 2026-09-18 复核修正验证

`pdm run check` 通过（14 passed、58 skipped）；本任务隔离 PostgreSQL 上五个既有集成文件
13 passed；OpenAPI 无差异。Ruff 的 `--show-files` 确认独立配置仍覆盖全部八个原有目标，
没有因目录迁移丢失检查范围。repository/UoW 为迁移文件和 import 更新，SQL 与事务 framing
没有改写；entities 的两类批量查询仍在一个 scope 内完成，hydration 在其外。


## 步骤 05 的采用与验收（2026-09-18）

Core 锁定正式 SDK 0.1.4 wheel，hash 与 main release asset 一致。ExtensionStateService 拥有短事务
和配置／状态规则，app/persistence/extension 拥有 session-bound SQL 与工厂。Host/route 全部 await，
Registry origin 的数据库读取结束后才进入 worker 执行既有 Registry HTTP 和 artifact 获取。
Source catalog 先提供 async batch upsert；完整 Source 用例仍属步骤 06。Twitter 的 state/config
消费者、启动前 reconciliation 和 Mail 默认配置读取已随接口适配，其他采集 SQL 仍属步骤 07。

已提前落实约定的 Host 0.2 窗口：app/version.py 为 0.2.0，七个 first-party producer 约束
>=0.2.0 <0.3.0，各自提供 breaking release intent；不直接修改 immutable release version。
旧 wheel 不会以放宽旧 metadata 的方式进入新 Host。正式 Core/Extension 发布仍须全量任务完成。

真实隔离 PostgreSQL 的 extension_probe.py 验证八个并发 state mutation 无丢失更新、
config/state transform 失败回滚、enabled RPC、启停路由、disable 持久化失败后的重启、
startup schema await 取消后 claim/route 清理和重新启用。另发现并修正 disable 的补偿范围：
RPC 已提交后的 Peer refresh 失败保持 disabled，不重启成与 durable intent 冲突的 runtime。

既有 SDK public callback 缺陷在实际采用阶段成为阻塞。ext-reg #39
https://github.com/InKCre/ext-reg/pull/39 已提交最小修复，完整 CI 通过，并用独立标准安装的
SDK 0.1.5 wheel 在 FastAPI 0.139.2 验证；源码 FastAPI 0.141.1 也通过。修复使用官方
iter_route_contexts，不遍历私有结构，维持 exact method/path 和 withdraw 语义。
Sir 已被请求单独授权合并 #39；此前授权仅限 #38。Core 仍采用正式 0.1.4，不用本地 wheel。
按唯一线性计划，必须待 0.1.5 正式交付、完成 callback 启用验收，才进入步骤 06。

本地完整 pdm check 通过（14 passed / 58 skipped），既有五个 PostgreSQL 文件 13 passed，
OpenAPI 无差异，release intent 检查通过。本轮没有宣称 #105 可合并。


## 步骤 05 完成与当前步骤（2026-09-18）

Sir 已授权合并 ext-reg PR，不再限于 #38；Core #105 仍只推进到可合并状态。
#39 已合并为 c7b529839e86cc3168c6c26ca991e4b476aa94a0，正式发布 run
35361700563 成功。Core 锁定 SDK 0.1.5，wheel hash
12d73c2757cc97a4137b6f326ee66ea6b289478f9d49e7a8244f736de124c71e 与 release 一致。
Host PostgreSQL probe 已加入真实公开 route 声明并通过启停、取消、重启。
步骤 05 的 artifact 阻塞解除，当前步骤为 06：Source → Sink → Job → Cron/scheduler。

### 步骤 06 验收进展

Source／Sink／Job／Cron 已采用异步 persistence。CronUnitOfWork 同时拥有 Job、Source 与 Cron repositories；
Job 创建和 occurrence 推进同事务。Job Handler 的 eligibility 接口及 Source／AI／Agent／Organization／
Semantic 的实际读取链一并 await；provider、handler、Sink lifecycle 均在短事务外执行。
隔离 PostgreSQL 的 job_probe.py 已通过并发 claim、取消收尾、八个并发 Cron occurrence 仅创建一个 Job、
Cron flush 后注入失败时 Job/occurrence 一起回滚。类型检查和数据库边界 lint 通过。

现有 RSS 测试的非法参数预期与当前 admission contract 不一致，改为验证提交拒绝；lexical 清理移除
并无必要的 RESTART IDENTITY，以现有 core runtime 权限执行，不扩大数据库权限。

步骤 06 已完成：完整 pdm run check 为 14 passed／58 skipped；隔离 PostgreSQL 的 lexical/RSS 五项验收全部通过，Job/Cron probe 通过。当前进入步骤 07，按 GitHub → RSS → Mail → Telegram → Twitter → Memos 迁移。

### 步骤 07 验收进展

GitHub、RSS、Mail 的 graph coordination 更名为 Reconciler，通过已绑定的 Core repositories 工作，
不再直接持有 Session；扩展应用入口决定 scope。Telegram 的 graph/update cursor 同事务，Twitter
修复先写 cursor 再提交 graph 的顺序，改为同一 SourceUnitOfWork，Job state 交回统一 close 持久化。
Memos 的 MemoGraph/AttachmentGraph 保留 graph grammar，用例通过必需的 GraphUnitOfWork 组合，
维持 primary delete 后独占资源 best-effort cleanup；异步并发归属检查使用有序附件行锁。

RSS 两项真实 PostgreSQL 验收、Mail graph/checkpoint probe、Telegram/Twitter checkpoint probe 已通过。
Memos 原有 13 项真实 PostgreSQL 验收通过，并补充单附件并发 owner 验证。本地缺 Dovecot distribution，
未把 Mail graph 验证冒充 IMAP 端到端验证；后续采用现有 Linux/preview 环境验证实际协议。

步骤 07 完成：全仓 gate 14 passed／59 skipped；Memos 13 项原有 PostgreSQL 验收与新增并发
附件归属案例通过，RSS 两项通过；GitHub snapshot/replay/list-removal/account-binding probe 通过，
Mail、Telegram/Twitter probes 通过。扩展 lint 覆盖除 GitHub legacy identity override 之外的全部
已迁移 producer，该 override 仅由旧 Stars 消费，随步骤 10 清零。当前进入步骤 08。

### 步骤 08 完成（2026-09-19）

Lexical／Semantic 的 SQL 已移入所属 persistence，维护按 batch upsert；Resolver／embedding
计算在事务外，原有 ranking、freshness 和 cutoff 保持。Graph navigation 的 HTTP、MCP、Agent
调用链原生 await；组织行为公开命令各自拥有事务，内部 helper 必需 GraphUnitOfWork。
媒体解释与 Rumination 的邻居改为批量查询；多实体 Tool 复用既有 get_entity_records。

隔离 PostgreSQL：Lexical 三项、Semantic 一项通过；Organization 原有五项与新增合成中途
写失败回滚一项通过。navigation_probe 验证方向、hop limit、cursor 和 endpoint closure。
全仓 gate 为 14 passed／60 skipped，lint、数据库边界、typecheck 全通过。
旧同步测试 setup 及少量旧业务兼容方法按步骤 10 清零；当前进入 09，不宣称 #105 可合并。

### 步骤 09 完成（2026-09-19）

PostgreSQL handler 不再自行建同步 engine/session；lifespan 启动单 writer，有界 1024 队列，
每批最多 100 条在独立 async transaction 写入，关闭最多五秒排空后再 dispose。
readiness 保留既有 worker 内独立 psycopg connection，CLI 与 HTTP 共用完整 contract 检查；
这是明确的隔离同步 adapter，不计作业务异步路径，也不宣称运行时零同步驱动。

查阅当前 APScheduler 实现确认 shutdown(wait=True) 不等待 async cleanup，因此复用现有
with_trace_id 包装跟踪调度回调，暂停 admission 后取消并等待，再关闭 Job/Sink/Extension。
runtime_probe 已用隔离 PostgreSQL 验证日志独立于业务回滚、线程 trace、调度取消收尾。
全仓 check 14 passed／60 skipped；PostgreSQL backend 下 import-only OpenAPI 成功且无差异。
当前进入步骤 10：迁移测试 setup、移除过渡 API、收敛长期治理和总体验收。

### 步骤 10 本地验收完成（2026-09-19）

删除运行时 SessionLocal／SQLDB_ENGINE、旧 BlockManager／RelationManager、InfoBaseManager 的
旧持久化入口，以及 Source、Storage、AI、Peer、Config 的同步兼容路径。清零扫描发现的 MCP
实体／Resolver 读取一并迁移；六个 Tool 通过真实 SDK 调用 + 隔离 PostgreSQL probe。
测试数据 setup/readback 使用 tests/database.py 独立 NullPool；业务效果仍通过生产异步入口验证。

长期治理由全 runtime Ruff 禁用能力 + AST ownership 检查构成，接入 pdm run check；合法／违规
样例覆盖别名、相对导入和 repository 事务生命周期。更新现有 Unit TDD 和最近指南，移除过渡
说明。原生 async 业务 + 独立日志 writer；同步 readiness/CLI adapter 的边界明确保留。

本地 check 14 passed／60 skipped；隔离 PostgreSQL 回归 38 passed／2 skipped 后，修复新 fixture
helper 对未生成 timestamps 的错误校验，失败目标复验 2 passed。三项无需真实 AI 凭据的语义
纵向验收通过；其旧 Tool 输入字段及 profile-scoped 清理问题已修正。OpenAPI 无差异。
Mail graph/checkpoint 已验证；本机没有专用 Dovecot distribution，未运行完整 IMAP 验收。
SVC 的远端 Docker 可用，但本轮未另建专用 IMAP harness，不冒充端到端验证。最终 head 仍需远端 artifact/portable-runtime/preview 结果。进入 11，评估可复用 benchmark。

### 步骤 11 性能工具与测量（2026-09-19）

新增按需 scripts/benchmark_database.py，真实 submit_graph + 批量 Block 读取，不加入 CI 性能阈值。
每次使用 UUID 标记，成功／失败都清理本轮专属数据；测后查询剩余 benchmark rows 为 0。
环境：macOS ARM64 Python 3.12.10，经 SVC SSH tunnel 访问 wsl.win-ws.localhost 的任务专属
Docker PostgreSQL 17.10 x86_64。不是 preview，也没有控制远端 CPU/网络竞争。

当前应用 revision cdfd113，100 Blocks + 99 Relations，30 次：并发 1 为 9.127 graph/s，
提交 p50/p95 67.001/253.365 ms，读取 10.071/54.081 ms；并发 8 为 51.354 graph/s，
提交 123.904/168.076 ms，读取 16.526/48.797 ms。两次零错误。原始 JSON 在本 packet。
这些是小样本当前版本结果，不能解释为相对旧同步版本的提升；池配置未调整。

### 最终关闭顺序复核

排空调度回调不能早于 JobManager 的受保护收尾，否则一次 shutdown cancel 可能打断已开始的
terminal database write。现顺序为 pause scheduler → JobManager shutdown/drain → 其余 callback
cancel/drain → Sink/Extension → lease/log/pool。Job execution 标记 closing，收尾开始后不再重复
取消；停止 admission 后拒绝新 claim。job_probe 增加 terminal write 暂停期间 shutdown 的交错，
验证最终 FINISHED 成功提交，已有 abort、Cron 并发和回滚场景仍通过。
