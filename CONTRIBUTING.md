# 参与贡献

遵循[组织治理](https://github.com/InKCre/.github/blob/main/GOVERNANCE.md)和[验证政策](https://github.com/InKCre/.github/blob/main/TESTING.md)。

<a id="development-setup"></a>
## 准备和验证

在工作树根目录使用 Python 3.12 和 PDM 2.28.0。在线可直接查看[共享文档](https://github.com/InKCre/docs)。要在本机阅读当前实现选定的版本，先运行 `git submodule update --init -- docs/_shared`。

```bash
bash scripts/automation/repository_check.sh prepare core
pdm run doctor
pdm run pre-commit install
```

用 `pdm run -l` 按命令名查用途。

- 想先查代码和[数据库访问边界](docs/30-unit-tdd/business-pipeline-and-authority.md#业务与事务边界)，运行 `pdm run lint`，无需启动数据库。
- 离线检查用 `pdm run check`。数据库回归用 `pdm run test:database --isolated`，需要 Docker Compose。
- 测图写入、批量读取、账务导入和聚合用[隔离性能基准](docs/40-deployment/development-environment.md#隔离性能基准)。三个命令均可把 JSON 结果直接重定向到文件。
- 用 [`pdm run test:mail`](docs/40-deployment/development-environment.md#邮件与存储验收) 验证邮件采集、回填、附件和刊物，需本机 Dovecot。
- 核对 GnuCash 导入、年结和报表导出用 [`pdm run test:accounting`](docs/40-deployment/development-environment.md#会计全年验收)。[测量 3,500 笔账单](docs/40-deployment/development-environment.md#账单批量测量)用 `pdm run test:bill-scale`。
- 改动宿主或扩展后，用 [`pdm run check:extension-sdk origin/main`](docs/40-deployment/first-party-extension-distribution.md#核对宿主兼容范围) 检查旧宿主能否提供扩展所用的接口。
- 核对可安装的扩展包用 [`pdm run check:extension-wheels`](docs/40-deployment/first-party-extension-distribution.md#本地构建和检查)。只想保留一个包时，可以按扩展目录名构建。
- [只改 CLI](cli/docs/development.md) 时运行 `bash scripts/automation/repository_check.sh prepare cli` 和 `pdm run check:cli`。
- [真实模型验收](docs/40-deployment/development-environment.md#真实服务验收)需显式提供凭据，会产生外部请求。加 `--collect-only` 可先查看场景。
- 启动 Core、选择本机或 SSH、跨仓联调见[隔离开发与验收](docs/40-deployment/development-environment.md)。

<a id="database-migrations"></a>
## 修改数据库

用 `pdm run db --help` 查各项命令。参阅[新增修订、登记和隔离回归](migrations/README.md)、[连接选择](migrations/README.md#选择数据库连接)和[数据库维护与恢复](docs/40-deployment/database-contract.md)。

<a id="release-intent"></a>
## 交付行为变更

按独立发行项目记录用户可知的变化。使用版本 PR 接纳版本和发布说明。发布与重试依据实际进入发行渠道的提交和制品，旧重试不能回退更新的已接纳版本。[组织发布纪律](https://github.com/InKCre/.github/blob/main/RELEASING.md) · [扩展发行](docs/40-deployment/first-party-extension-distribution.md)

<a id="container-contract"></a>
## 运行镜像

[容器与制品纪律](docs/40-deployment/docker.md)

<a id="shared-docs-and-skill-discovery"></a>
<a id="shared-doc-update-order"></a>
## 修改共享文档

[共享归属与发布](docs/_shared/00-meta/submodule-operations.md)

<a id="security-reports"></a>
## 报告问题

[公开问题与建议](https://github.com/InKCre/impl-py/issues/new/choose) · [私下报告](SECURITY.md)
