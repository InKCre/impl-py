# Heroku

## Artifact And Authority Model

官方 Heroku 生产运行 Python App 和独立 PostgREST transport。两者由 GitHub 交付，Python App 使用 GHCR 的原始 OCI 内容。镜像和适配层见 [Docker](docker.md)，官方目标与非秘密连接合同见[生产 profile](../../deploy/profiles/production.json)。自托管 fork 使用[单独入口](heroku-neon-self-host.md)。

数据库 owner URL 只给受保护的交付作业。Heroku config vars 在同一 app 内对所有 dyno 可见，Release Phase 因此只运行无操作 guard。Python App 和 PostgREST 分别使用 `inkcre_core` 和 `authenticator` URL。日志存储以后端共享配置为准，见[可观测性](observability.md)。

## Pull Request Previews

[Preview 工作流](../../.github/workflows/preview-deploy.yml)驱动受信同仓 PR 的一对 Eco 应用和独立 Registry Pages alias，[数据库分支工作流](../../.github/workflows/branching-database.yml)管理同号、有时限的隔离分支。名称由仓库与 PR 身份确定，清理先给 Registry alias 发布 no-cache tombstone，再删除两个精确的应用。Registry 发布和 Neon 清理各自有独立状态。

受信 controller 读取完整 PR 文件清单。只有根 `tests/` 独占变更可跳过应用交付；重命名同时核对两端路径，清单不完整或 SHA 变化时继续正常判定流程。数据库分支检查、已存在现场与关闭清理独立于这项优化。普通 `scripts/` 文件为镜像输入，仍触发交付。精确 SHA 检查、镜像构建与凭据注入边界以 [Preview 脚本](../../scripts/automation/preview_workflow.sh)和[部署脚本](../../scripts/automation/preview_delivery.sh)为准。

排查失败先看交付摘要中的目标 SHA、Registry snapshot、期望与实际 migration head、进程 release、Peer 广告和探测。Registry 或镜像某一步已成功时，后续仍可能失败；旧应用 release 身份不能证明本轮生效。Pages 命令确认交付，边缘读取及业务验收另行检查。同一 PR 分支保留数据与已运行迁移；如果候选移除了先前执行的迁移，保留该分支作诊断并修复前进路径。需要用全新数据库验证时，从新 PR 创建隔离分支。跨仓验收还应核对实际使用的 Registry 与 Distribution，而非只看预览的进程 fallback。

## Canonical Production

正常交付只在受保护主线提交改变根 Core 版本时选中该制品；仅发行 Extension 时，Core 发布可以成功且无部署动作。手动 dispatch 可恢复交付当前候选。选择条件见[生产工作流](../../.github/workflows/production-deploy.yml)。按数据库状态选择后续操作。

- [常规交付](../../.github/workflows/production-deploy.yml)只采用受保护 `main` 的精确候选 OCI 镜像，要求现有数据库已经符合候选合同。候选不兼容时先走维护。交付只重建 PostgREST 端口适配镜像与无操作 guard；转运前后比对 Docker 镜像配置 ID，不要求不同 Registry 的 manifest digest 字符串一致。
- [只读预检](../../.github/workflows/production-readonly-preflight.yml)从准确生产目标读取数据库、Heroku config 和精确镜像证据。只读 repeatable-read 快照涵盖迁移/合同、Peer 租约、Extension 选择、Job、角色权限和数据库会话。比对两个运行服务的连接目标、角色和 JWT 配置，不输出值，并验证 Python App 的确定性 Peer ID。它能显示 profile 与实际目标偏差，不能证明外部写入者已停止。
- [生产维护](../../.github/workflows/production-maintenance.yml)是应用新数据库合同的唯一生产入口。风险、恢复点和失败后的动作见下文与 [Neon 恢复](neon.md#manual-recovery-evidence)。

交付摘要区分镜像候选、探测、当前 Heroku release 与 `stable` 晋升。Python App 需通过 liveness 与 readiness；PostgREST 需证明授权读写及清理、匿名和错误签名拒绝，两侧保持 Eco。普通发布探测失败时原样保留现场供排查。`stable` 只在通过探测后移动，晋升失败不撤回已健康的运行实例。没有发布动作或部分完成的摘要都不能视为生产已经切换。

维护要求全新 dispatch、当前 `main`、受保护 production environment，并由操作人明确确认其他 Peer 与直连写入者已停止。作业先预检和转运精确镜像，再停两个 app 并核实没有活跃 dyno。第二次快照会阻断活跃 Peer 租约、运行中 Job 或仍可写的 DB 会话。只有无打开事务的 idle 客户端后端可保留，以容纳连接池残余。idle in transaction、aborted transaction、非空事务开始时间和未知状态都阻断。快照保留所有会话，停外部写入仍由操作员负责。

例行恢复点通过 [Neon 操作手册](neon.md#manual-recovery-evidence)约束。通过停机与恢复点检查后，维护才初始化并验证新合同、发布预先转运的镜像并执行运行探测，顺序由[维护工作流](../../.github/workflows/production-maintenance.yml)和[控制脚本](../../scripts/automation/production_maintenance.sh)维护。

维护拒绝直接 rerun，以免跳过未确认的状态。按失败点处理：

- 尚未开始 scale 时，原服务仍运行。停机途中失败时核对两个 app 的实际 formation 与数据库状态。
- 可以确认 `db init` 未开始时，先验证 schema 仍与停机前 inventory 相容，再恢复原 formation。
- `db init` 已开始时可能部分迁移。保持两个 app 停止，检查实际 schema，再决定前进修复或[恢复已确认的 Neon 分支](neon.md#manual-recovery-evidence)。旧镜像须等数据库合同验证后才可启动。
- 探测失败会尝试重新停两个 app，需核实实际 formation，确认新执行时使用已核实的状态和恢复点。

## PostgREST Runtime Contract

PostgREST 是单独的 app。变量及准入组合以[交付脚本](../../scripts/automation/production_delivery.sh)和[数据库合同](database-contract.md)为准。签名与 audience 由 PostgREST 验证，数据库 pre-request 校验 issuer、role、日期类型和有效期。现在的[准入迁移](../../migrations/versions/09a921a95314_remove_peer_jwt_lifetime_cap.py)已移除按签发时长限制的上限；默认签发期限仍由 [App 配置](../../app/settings.py)决定。

## Secret Boundary

受信同仓 preview 只能使用独立 `preview` environment 的 Heroku、Cloudflare 授权和角色密码；fork 不进入该环境。官方生产只从 `main` 进入 `production` environment，使用独立 Heroku 授权和角色密码。[Preview](../../.github/workflows/preview-deploy.yml)和[生产工作流](../../.github/workflows/production-deploy.yml)声明准确的变量、环境覆盖和凭据注入点。仓库 `JWT_SECRET` 为两条官方 lane 共用的签名权威，Core 和 PostgREST 每次交付收到同一值。

Heroku preview 授权 `GitHub InKCre/impl-py preview CD` 的现有到期记录为 2027-07-23。到期前轮换，确认新授权能完成预览交付后撤销旧凭据。

## Migration Constraint

迁移只在对应受信 lifecycle 运行，[数据库合同](database-contract.md)给出命令和检查。回退 Web 镜像不会回退数据库。

实际运行计划为 Eco 时，部署所有者承担 dyno 费用和额度。App 可各自休眠，先访问 Python App 的 `/readyz`，等待数据库与 bootstrap 完成；只访问 PostgREST 不会续约 Python Peer。休眠期间不会执行计划任务，过期租约也无法唤醒进程。与数据库计算休眠的区别见 [Neon](neon.md#scale-to-zero-compatibility)。

## Retired Runtime

官方环境由生产与合格 PR 的短期预览组成。Heroku pipeline 的 GitHub 集成保持断开；GitHub Actions 通过 Heroku API 管理 app 归属和清理，开启 Heroku 集成会重建第二个 webhook 管理入口。
