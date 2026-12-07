# Contributing

独立改动从最新默认分支建任务工作树。只有依赖另一项未合并改动时，才从直接父分支开始。分支、堆叠 PR 和合并遵循[组织 Git 治理](https://github.com/InKCre/.github/blob/main/GOVERNANCE.md)。

<a id="development-setup"></a>
## 开始开发

```bash
git submodule update --init --recursive
pdm install -G app -G dev --frozen-lockfile
pdm run pre-commit install
pdm run doctor
```

每个 checkout 安装自己的 hook。搬动 checkout 后重建含旧绝对路径的虚拟环境并重装 hook。工具链版本见 [Python 选择器](.python-version)和 [doctor](scripts/doctor.py)。要启动服务或让另一仓的 App 接入本工作树，请看[开发环境](docs/40-deployment/development-environment.md)。

## 验证改动

| 想回答的问题 | 操作与判据 |
| --- | --- |
| 不依赖外部服务的仓库检查能否通过？ | 根目录运行 `pdm run check`。组合命令由 [pyproject.toml](pyproject.toml) 定义。CLI 有自己的[开发与验证入口](cli/docs/development.md)。 |
| S3 对象读写和条件更新是否正确？ | 运行 `pdm run test:s3`。首次用 Go 1.24 或更新版本构建固定版本的 [gofakes3](https://github.com/johannesboyne/gofakes3)，随后复用工作树内的缓存。每次启动独立的回环内存服务，验证字节读写、冲突处理和删除。SigV4 校验和浏览器跨域由实际 S3 兼容服务的联调覆盖。 |
| PostgreSQL 上的业务场景是否成立？ | `pdm run test:database`。使用已迁移、**可独占丢弃**的 PostgreSQL，并同时提供业务角色和有建库权限的迁移角色连接。准备方式和测试标记见[独占 PostgreSQL 回归](docs/40-deployment/development-environment.md#独占-postgresql-回归)。 |
| Python Peer 与另一 App 真能协作吗？ | 用[同一工作树的 profile 和就绪记录](docs/40-deployment/development-environment.md#shared-runtime-boundary-diagnostics)连接双方，按业务路径从一个 Peer 写入、由实际消费者读回。 |
| 真实第三方、凭据或交付路由是否可用？ | 选已获授权且适合该场景的 [PR Preview](docs/40-deployment/heroku.md#pull-request-previews) 或指定自部署。核对候选 SHA、数据库分支、实际加载的 Distribution 与所测动作。环境不可用时在任务记录留下已验证范围和恢复条件。 |

完整 CI 还包括制品、独立 CLI、数据库等作业。某个本地检查通过、测试被跳过、发布流程成功或 `/readyz` 返回 200 各有不同含义。优先用类型、约束或构建检查保证可直接执行的事实。新增测试应针对可信回归与当前证据缺口。选择测试和新增测试的条件遵循[组织验证政策](https://github.com/InKCre/.github/blob/main/TESTING.md)。

<a id="database-migrations"></a>
## 修改数据库

模型变更后的生成、DDL 审阅、摘要登记、显式升级及不可改写的历史见[迁移作者指南](migrations/README.md)。环境初始化、回收与角色权限见[数据库生命周期](docs/40-deployment/database-contract.md)。

<a id="release-intent"></a>
## 交付行为变更

Core、CLI 和各第一方 Extension 分别发行。每个行为受影响的项目在自己的 `.changes/` 加入非空 [Towncrier fragment](towncrier.toml)，PR 正文列出这些项目。标题按主要项目或扩展 ID 取 scope。包的 README 也是分发输入。具体哪些路径需要 fragment 由[发行变更判定](scripts/release.py)维护；只动普通贡献文档或纯发布工具时无需编造发行新闻。

```bash
pdm run towncrier create --config towncrier.toml --dir extensions/<extension-id> +.<type>.md
```

提交候选后运行发行检查。检查按 `origin/main...HEAD` 识别受影响项目和新增片段。

```bash
pdm run check:releases --base origin/main
```

功能 PR 保留现有版本号和生成的 changelog。准备发行时，从 Actions 的 [Prepare Version PR](.github/workflows/release-pr.yml) 选择 `main` 运行。留空会准备所有有待发片段的项目，也可以输入以空格分隔的项目名。工作流更新同仓 `release/next` 的 Version PR，列出版本、changelog，以及 Core 的目标渠道 `stable`。GitHub 会要求有写权限的维护者在机器人更新的 PR 上启动工作流检查。也可从最新主线运行 `pdm run release:prepare <project>`，从同仓 `release/project/<project>` 发起 Version PR，并在正文列出这次的版本、changelog 和 Core 渠道。

合并 Core Version PR 后，[Publish Core release](.github/workflows/core-release.yml) 把该合并提交已验证的 schema 镜像发布为 `ghcr.io/inkcre/impl-py:<Core 版本>`，并在同一次运行将 `stable` 指向同一 digest。需要恢复时可重跑发布，或在 `main` 手动运行 Publish Core release 并填入该 Version PR 的完整合并 SHA。源镜像缺失时先重跑对应的制品发布。重试保留已发布版本的 digest 与较新的 `stable`。

CLI 和各 Extension 仍由各自的工作流独立发布。见 [CLI 发布](.github/workflows/cli-publish.yml)及[扩展发行](docs/40-deployment/first-party-extension-distribution.md)。

<a id="container-contract"></a>
## 运行镜像

本地 Compose、镜像的 web/数据库/就绪命令及部署角色见[容器手册](docs/40-deployment/docker.md)。生产只应用已登记迁移。

<a id="shared-docs-and-skill-discovery"></a>
<a id="shared-doc-update-order"></a>
## 修改共享文档

共享合同由 `InKCre/docs` 维护，本仓只读挂载 `docs/_shared`。走[共享文档更新入口](.agents/skills/edit-svc-shared-docs/SKILL.md)先交付 Hub 的改动，再单独更新 Spoke 引用。本实现的设计、部署和本机信息见[文档索引](docs/index.md)。

<a id="security-reports"></a>
## 向项目报告问题

普通问题和建议使用本仓的 [GitHub Issue 表单](https://github.com/InKCre/impl-py/issues/new/choose)。标题与正文、原生 Issue 类型、Project 优先级和少量 label 的分工见[组织贡献指南](https://github.com/InKCre/.github/blob/main/CONTRIBUTING.md)。跨仓工作由一个追踪 issue 串起各仓 PR、发布依赖和实际验收。

疑似越过权限边界的问题请使用[私下报告渠道](SECURITY.md)。
