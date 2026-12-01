# Generated database contract

此目录用于构建 OCI 制品时嵌入数据库合同，源码只登记本入口。[主线制品工作流](../../.github/workflows/artifact-publish.yml)在独立中性数据库初始化后运行[导出脚本](../../scripts/automation/runtime_contract.sh)；[制品验证器](../../scripts/automation/runtime_artifact.sh)拥有准确的文件清单及同一提交证据。产物包括角色、全库 schema、用于继续 lifecycle 的 Alembic 与合同状态，以及证明来源的 manifest。应用数据不进入制品。

初始化、恢复和 readiness 操作从[数据库合同](../../docs/40-deployment/database-contract.md)进入。
