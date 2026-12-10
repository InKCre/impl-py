# Heroku

## Artifact And Authority Model

官方 Heroku 生产运行 Python App 和独立 PostgREST transport。两者由 GitHub 交付，Python App 使用 GHCR 的原始 OCI 内容。镜像和适配层见 [Docker](docker.md)，官方目标与非秘密连接合同见[生产 profile](../../deploy/profiles/production.json)。自托管 fork 使用[单独入口](heroku-neon-self-host.md)。

数据库 owner URL 只给受保护的交付作业。Heroku config vars 在同一 app 内对所有 dyno 可见，Release Phase 因此只运行无操作 guard。Python App 和 PostgREST 分别使用 `inkcre_core` 和 `authenticator` URL。日志存储以后端共享配置为准，见[可观测性](observability.md)。

## Pull Request Previews

[构建工作流](../../.github/workflows/preview-build.yml)在同仓 PR 打开、重开或更新时构建精确 head 的镜像与插件包，只提供读取 GitHub 的权限。[交付工作流](../../.github/workflows/preview-deploy.yml)从 `main` 核对构建运行、当前 PR 和精确 head，等仓库检查及 Neon 分支就绪，再下载同次构建的产物。它更新该 PR 固定的一对 Eco 应用和静态插件包 Pages 地址。 [Neon 分支工作流](../../.github/workflows/branching-database.yml)管理同号、有时限的数据库分支。

只有完整 PR 差异均在根 `tests/` 时跳过应用构建。交付等待期间及写入各平台前复查精确 head，PR 已关闭或已更新时跳过过期候选。关闭 PR 会触发同一交付工作流核实终止状态，把静态包地址换成关闭页，并删除这一对应用。部署与关闭按同一个 PR 排队。关闭清理可在 `main` 上手动重跑 `Preview application`，输入已关闭的 PR 编号。

Preview 的两组运行角色使用该 PR 的 Neon 直连地址。部署应用前分别验证 `inkcre_core` 和 `authenticator` 登录及读取，后者通过 `authenticated` 角色执行。排查失败先看交付摘要中的目标 SHA、Registry snapshot、期望与实际 migration head、角色登录、进程 release、Peer 广告和探测。Registry 或镜像某一步已成功时，后续仍可能失败；旧应用 release 身份不能证明本轮生效。Pages 命令确认交付，边缘读取及业务验收另行检查。同一 PR 分支保留数据与已运行迁移；如果候选移除了先前执行的迁移，保留该分支作诊断并修复前进路径。需要用全新数据库验证时，从新 PR 创建隔离分支。跨仓验收还应核对实际使用的 Registry 与 Distribution，而非只看预览的进程 fallback。

## Canonical Production

官方 Demo 从受保护 `main` 自动部署通过制品核验的当前提交。每个提交仍发布精确制品。自动部署会比较当前提交与最近一次实际完成发布及探测的 Demo 源码。两者差异仅涉及 `CONTRIBUTING.md` 和 `docs/` 下的 Markdown 时，作业在摘要记录基线并跳过 Heroku 交付。若最近的交付失败或无法确认基线，则继续常规交付。

正式版本和 `stable` 由 Version PR 合入后触发的发行作业交付。Demo 与发布渠道各自记录结果。手动 dispatch 可直接重试当前 `main` 的 Demo 交付。重新运行已选中当前提交的交付作业时，也会走常规交付。 [Demo 工作流](../../.github/workflows/production-deploy.yml)

- [常规交付](../../.github/workflows/production-deploy.yml)转运该提交的精确 OCI。DB 检查只读并报告当前与所需修订。通过后生成已配置角色的运行连接，交付 Core 和 PostgREST。需要应用新合同或轮换数据库角色密码时，走维护。交付只重建 PostgREST 端口适配镜像与无操作 guard。转运前后比对 Docker 镜像配置 ID。
- [只读预检](../../.github/workflows/production-readonly-preflight.yml)从准确生产目标读取数据库、Heroku config 和精确镜像证据。只读 repeatable-read 快照涵盖迁移、合同、Peer 租约、Extension 选择、Job、角色权限和数据库会话。比对两个运行服务的连接目标、角色和 JWT 配置，并验证 Python App 的确定性 Peer ID。停外部写入者由维护人员确认。
- [生产维护](../../.github/workflows/production-maintenance.yml)准备精确制品、暂停旧服务并取恢复点。GitHub Actions 运行 `db init` 应用并验证数据库合同，然后向 Heroku 发布新版。迁移命令也可作为独立数据库操作运行。风险与失败后的动作见下文与 [Neon 恢复](neon.md#manual-recovery-evidence)。

交付摘要记录目标提交、镜像 digest、实发 Heroku release 和探测结果。Python App 探测 liveness 与 readiness，PostgREST 探测授权读写及清理、匿名和错误签名拒绝，两侧保持 Eco。普通交付探测失败时保留现场供排查。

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

交付与关闭使用 `main` 专用的 `preview` environment。控制器用其中的 `PREVIEW_JWT_SEED` 派生每个 PR 独立且稳定的 JWT 签名密钥及数据库运行角色密码。候选镜像执行迁移时只有目标 Preview 数据库凭据，分支 owner 密码先在核对过的 PR 子分支上重置。Core 和 PostgREST 共用该 PR 的签名密钥，官方生产仍使用其独立配置。

用 Web App 连接时，由具有该 Preview Heroku 访问权限的操作者读取 Core 的 `JWT_SECRET`，填入对应的 Preview 连接。对同一个 PR 推送新提交会继续使用相同的签名密钥。

Heroku preview 授权 `GitHub InKCre/impl-py preview CD` 的现有到期记录为 2027-07-23。到期前轮换，确认新授权能完成预览交付后撤销旧凭据。

## Migration Constraint

迁移只在对应受信 lifecycle 运行，[数据库合同](database-contract.md)给出命令和检查。回退 Web 镜像不会回退数据库。

实际运行计划为 Eco 时，部署所有者承担 dyno 费用和额度。App 可各自休眠，先访问 Python App 的 `/readyz`，等待数据库与 bootstrap 完成；只访问 PostgREST 不会续约 Python Peer。休眠期间不会执行计划任务，过期租约也无法唤醒进程。与数据库计算休眠的区别见 [Neon](neon.md#scale-to-zero-compatibility)。

## Retired Runtime

官方环境由生产与合格 PR 的短期预览组成。Heroku pipeline 的 GitHub 集成保持断开；GitHub Actions 通过 Heroku API 管理 app 归属和清理，开启 Heroku 集成会重建第二个 webhook 管理入口。
