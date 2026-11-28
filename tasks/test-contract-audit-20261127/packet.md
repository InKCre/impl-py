# 测试契约与验收审计

在独立 worktree 和 `feat/test-contract-audit-20261127` 分支审计并实际改进 impl-py 的测试与验收体系，提交、推送和创建中文 PR，不合并。用户已授权完整交付；旧审计现场只读保留。

第四轮从 `39f4d18` 出发重新复核原有和新增测试、支撑、验收及门禁。审查依据、同口径计量、开发库重置修复和待处理的 Job 过期竞态见 [independent-recheck.md](independent-recheck.md)。第三轮的删项和剩余证明见 [pruning.md](pruning.md)。普通子代理按全局模型规则使用 GPT-6.2 Sol，Astra 仅用于 advisor。

基点为 `origin/main` 的 `9f75cbb`。以关键用户行为、内部不变式和独立契约判断价值，保留跨层独立风险，不追求删行或数量。应用公开 prune-tests、OpenClaw test-audit（含 CAMPAIGN 与适用 references）及 abyss 425a286 的 test-hygiene / test-adequacy；不声称取得其他原版技能。

本机 PDM 2.28.0、Python 3.12。svc CLI 不识别仓库 schema 4，验证使用仓库既有命令，不修改共享运行态。本任务创建远程 Docker 一次性 PostgreSQL，并经专用本机端口转发；各责任区使用独立数据库。任何破坏性验证不连接共享环境；重型构建用 agent-build。禁止 LiteLLM。

## 计划

1. 记录所有维护测试入口、基线状态和 CI 路由；按生产责任区归属测试及验收。
2. 逐区读取完整用例、调用方和历史，记录保留、修复、合并、删除及剩余证明；取得独立判断。
3. 实施证据支持的改进，产品缺陷保留修复前失败与修复后通过证据。
4. 执行相关验证及仓库门禁，独立复核覆盖保留与执行边界；交付中文 PR 和限制。

基线：完整显式测试选择无数据库时 224 通过、85 跳过；一次性 PostgreSQL 为 291 通过、5 失败、13 跳过。CLI 原有 3 测试通过，旧 Pyrefly 在隐藏 worktree 路径排除了源码，已修配置并用错误赋值反证门禁有效。

已确认并分别提交：路径搜索被平行边页截断误判无路；Memos 并发上传丢失附件；历史迁移遗漏非空扩展状态的删除保护 trigger（通过新增迁移恢复）。后两类持久化回归与路径回归均保留目标红灯，不把坏fixture或环境错误当产品失败。另修复 Job 验收生命周期、CalDAV污染、错误原因断言，正式接入被遗漏的候选协议和持久化测试。

PR #201 上一轮交付为 6096624，其 CI 与 Preview 通过。复审发现旧知识账本没有完整落实测试专用生产代码清理，且把部分公开 CLI、来源、脚本验收缺口当作后续工作。以相同 main 基点重新核对所有维护声明、手工和可执行验收入口、支持层及生产消费者。`baseline-inventory.md` 按文件核对原始基线，两轮决策和控制记录见六份账本。新工作继续更新同一 PR。

第二轮已完成六个责任区的实施与独立保留复核。产品修复独立提交，关键新旧证明、实际外部验收及剩余边界汇总在 [verification.md](verification.md)。CI 以相同 pytest 集合在独立 PostgreSQL 上运行，CLI 与制品走各自入口。交付沿用 [PR #201](https://github.com/InKCre/impl-py/pull/201)，保留本工作树和原取消任务现场。
