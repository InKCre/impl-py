# 参与贡献

遵循[组织治理](https://github.com/InKCre/.github/blob/main/GOVERNANCE.md)和[验证政策](https://github.com/InKCre/.github/blob/main/TESTING.md)。各工作树安装独立 Python 环境与 hooks。通过 PDM 在选定环境执行项目维护入口。

<a id="development-setup"></a>
## 验证改动

按实际受影响的消费者选择验证。包边界由发布制品的独立消费者验证。跨仓联调以实际写入和另一个消费者的读回为证据。真实第三方与凭据使用已有授权的 [Preview](docs/40-deployment/heroku.md#pull-request-previews) 或指定自部署。运行隔离与可丢弃数据库见[开发验收](docs/40-deployment/development-environment.md)。

<a id="database-migrations"></a>
## 修改数据库

[迁移纪律](migrations/README.md) · [数据库与恢复](docs/40-deployment/database-contract.md)

<a id="release-intent"></a>
## 交付行为变更

按独立发行项目记录用户可知的变化。使用版本 PR 接纳版本和发布说明。发布与重试依据实际进入发行渠道的提交和制品，旧重试不能回退更新的已接纳版本。[组织发布纪律](https://github.com/InKCre/.github/blob/main/RELEASING.md) · [扩展发行](docs/40-deployment/first-party-extension-distribution.md)

<a id="container-contract"></a>
## 运行镜像

[容器与制品纪律](docs/40-deployment/docker.md)

<a id="shared-docs-and-skill-discovery"></a>
<a id="shared-doc-update-order"></a>
## 修改共享文档

从[共享文档维护技能](.agents/skills/edit-svc-shared-docs/SKILL.md)进入。

<a id="security-reports"></a>
## 报告问题

[公开问题与建议](https://github.com/InKCre/impl-py/issues/new/choose) · [私下报告](SECURITY.md)
