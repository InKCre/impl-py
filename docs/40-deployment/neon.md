# Neon

## Why This Doc Exists

按部署的运行计划和数据保留要求选择 Neon 配置。官方生产、预览、自托管各自有明确的数据库分支和角色边界。

## Scale-To-Zero Compatibility

Neon 计算可休眠时设置 `DATABASE_SCALE_0=true`。[App 配置](../../app/settings.py)读取该值，[`app/core.py`](../../app/core.py)据此启用 SQLAlchemy `pool_pre_ping`，在取出池连接时检查连接，让首个数据库访问处理计算恢复后的旧连接。数据库唤醒可能增加首个请求的延迟；用 `/readyz` 确认目标 App 最终可用。

计算休眠与 Heroku/Render Web 进程休眠是两件事。访问数据库可以唤醒 Neon 计算，不能续约离线的 Python Peer 或补跑 Cron。启用计算休眠会改变延迟与资源使用，实际计划的计算费用和配额由部署所有者承担。

## Branching Workflow

[Neon 分支工作流](../../.github/workflows/branching-database.yml)从隔离的 `preview-base` 创建/复用精确 PR 分支，关闭时只删除该身份。分支期限与 provider 配置见[分支脚本](../../scripts/automation/preview_database.sh)。普通 push 验证不分配 Neon 分支。

重建 `preview-base` 的前提是根 `production` 的准确身份。由于旧 web `authenticated` 角色使 schema-only 分支不适用，一次性 bootstrap 从普通子分支开始，用[受限净化脚本](../../scripts/sanitize_preview_base.py)清空全部已知应用表并保留 `alembic_version`，将数据库身份由 `production` 重置为 `runtime`，验证当前 head、零应用行后才允许创建 PR 子分支。生产数据不得进入 PR 分支。精确候选负责后续角色归一、迁移、catalog 对齐和 readiness。

分支保护能力和额度由目标 Neon 计划决定；仓库约束通过精确父分支、基线名称、子分支身份和到期实现。扩大管理权限前先核实 provider 保护设置。维护和测试都要留出足够分支容量，并清理已结束用途的临时分支。

## Manual Recovery Evidence

[生产维护](heroku.md#canonical-production)停机并检查写入会话后，按[维护脚本](../../scripts/automation/production_maintenance.sh)在准确生产分支的已刷盘 WAL LSN 创建无 compute、无到期时间的恢复分支。脚本同时检查 backup 与保留失败现场所需的分支额度，核对分支关系和 endpoint 后才允许迁移。备份分支由操作人员保留到恢复窗口结束。

The recovery branch captures database data and SQL-level roles, memberships, and grants at the
chosen LSN. Neon role passwords are control-plane state: restoring branch data does not restore
an earlier password. Keep the current configured production credentials authoritative and
verify them against the restored branch before starting either service. Do not place credentials
in a branch receipt or database manifest.

If migration has changed production and recovery is required, stop both services and restore the
existing production branch from the confirmed backup branch at its current head. Production
already has child branches, including retained previews and backups, so Neon requires
`preserve_under_name`; this saves the failed current state under a new branch and moves its
children there. See the provider [restore API contract](https://api-docs.neon.tech/reference/restoreprojectbranch). Verify the production branch ID, default status, endpoint IDs, parent relationship,
and preserved child list after restore. Do not start an old image until the schema has been
verified compatible with it. Keep both the recovery branch and preserved failed-state branch
until the recovery window is closed.

The restore request targets the existing production branch ID and names the backup branch as its
source. Omit `source_lsn` to restore the backup branch's current head, and provide a unique
`preserve_under_name`, for example:

```json
{
  "source_branch_id": "br-maintenance-backup",
  "preserve_under_name": "core-py-failed-state-<run-id>"
}
```

For other operator-led backup/restore or branch cutovers that need portable archive evidence：

1. create the intended backup or Neon checkpoint from the live branch;
2. stream a PostgreSQL custom archive directly into encryption without writing plaintext;
3. retain object privileges in the archive, but exclude provider-owned default ACL entries
   from the restore list;
4. restore into a separate branch;
5. compare a value-free manifest containing the Alembic head and every application-table
   row count;
6. require an empty provider schema diff and a passing checked-in readiness command.

For an isolated Neon snapshot restore qualification, keep the restore unfinalized and inspect the new
branch returned by the restore operation. Record the production branch and endpoint identities
before the request, then verify the restored branch and its compute belong to the new branch and
the production mappings remain unchanged. Do not target or finalize the production branch during
a qualification. Wait for every returned operation to finish before connecting.

Run candidate schema initialization only against the verified restore branch. Compare the same
snapshot before and after migration using hashes or value-free manifests: all unchanged application
tables, shared Extension config/state, migrated legacy selection data and the required database
roles must remain intact. Keep raw data and credentials out of CI artifacts and summaries; retain
only the resource identities and non-secret verification results in the existing recovery record.
Snapshot and restore-branch cleanup is an explicit operator action after the recovery window closes.

Do not drop and recreate Neon's `public` schema during restore. A database-owner connection
cannot recreate provider-owned default privileges, while `pg_restore --clean` can replace the
archive-listed application objects without disturbing those provider defaults.

The value-free manifest command is:

```bash
DATABASE_URL=... pdm run db:manifest
```

The manifest records the database's observed lineage，application schema and row counts。It is an operator-invoked
backup/restore observation，not an automatic production-deployment gate；`db ready` owns the strict current artifact contract。

Portable archives, checksums, manifests, and credentials are operational artifacts outside
Git and CI. Production rows are recovery data, never seed data.

## Legacy Schema Convergence

An Alembic head is lineage evidence, not proof that a database matches current metadata.
When a published history has been rewritten or a long-lived database predates it:

1. preserve the live dataset and collect `alembic check` evidence on a disposable copy;
2. correct metadata to the intended contract instead of blindly accepting generated drift;
3. append one convergence revision that works from both the fresh and legacy shapes;
4. refuse lossy narrowing and unexpected NULL-value repair;
5. compare value-free manifests before and after the migration;
6. require `alembic check`, readiness, and the fresh-database artifact job to pass.

Do not stamp a legacy database past a convergence revision. Stamping changes lineage only;
it neither applies nor verifies the schema transition.

## Production Branch

官方生产的 `production` 是活动 Neon 项目的根、默认和无 TTL 分支，期望 parent 值显式为 `null`。具体生产目标见[部署 profile](../../deploy/profiles/production.json)及[交付脚本](../../scripts/automation/production_delivery.sh)。常规交付验证现有数据库已符合候选合同；初始化和升级由单独维护入口执行。

Native App 与 PostgREST 从同一精确分支获得角色专用的 pooled URL；受保护的 lifecycle 作业独占 direct owner `MIGRATION_DATABASE_URL`。Heroku config 无 owner URL。

## Current Topology And Retired Project

活动拓扑为 `production`、净化后无 TTL 的 `preview-base` 子分支、合格未关闭 PR 的到期子分支。旧项目保留期由 provider 管理，活动运行、工作流和凭据只指向活动项目。

## Operational Implication

从 PR 预览、生产维护或自托管入口认领准确分支。移除分支前确认已无运行、回退或证据用途。
