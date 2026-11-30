# InKCre Python Implementation

本仓交付 Python SDK、HTTP Peer、CLI 及第一方 Python 扩展，拥有数据库 schema 与迁移。

## Mental Model

所有已准入的 Peer 共用一个信息库和数据库协议。Peer 可以提交 Job，也可以领取自己有能力执行的工作。采集、整理和应用各有职责；共享信息和业务状态在执行者停机后仍然存在。

设计时先找出共享状态、业务合同和各方可执行的能力，再决定直接读写、提交 Job 或委派 Peer。称呼可运行产品时用 App，讨论在线身份与能力时用 Peer；HTTP 等协议的 client 保持协议含义。同一扩展的不同 Distribution 共享业务与数据合同。见[拓扑](docs/_shared/20-product-tdd/unit-topology.md)、[状态与权限](docs/_shared/20-product-tdd/system-state-and-authority.md)、[知识能力](docs/_shared/20-product-tdd/knowledge-capability-contract.md)与 [Core/App 边界](docs/_shared/20-product-tdd/core-app-boundary.md)。

## Knowledge Owners

[文档索引](docs/index.md)按读者路由到产品需求、跨实现合同、本仓设计与部署。共享 Hub 只读挂载在 `docs/_shared/`；修改合同走[共享文档工作流](.agents/skills/edit-svc-shared-docs/SKILL.md)。查可执行事实直接读源文件、配置和测试，修改子树前读最近的 `AGENTS.md`。验收、特定操作授权与阶段性决策归[任务记录](tasks/README.md)。

## Repository Map

[SDK](inkcre_core/README.md) 拥有模型、领域操作和持久化。`app/` 组合服务、Sink 和扩展，[run.py](run.py) 启动 HTTP Peer。服务保留 `app.business.*`、`app.schemas.*`、`libs.*`、`utils.*` 兼容导入，wheel 只交付 SDK。[CLI](cli/README.md) 和[扩展](extensions/README.md)独立发行。[迁移](migrations/README.md)由本仓追加维护。

## Development Constraints

- Python 使用 PDM，经 `pdm run` 执行。`.env` 是 dotenv 数据，交给应用读取。
- 开发运行时、跨仓联调和按风险选择验证见[贡献指南](CONTRIBUTING.md#验证改动)。破坏性数据库测试只用可丢弃的独占环境；真实第三方凭据、协议与交付路由优先使用合适的 Preview。
- 运行之前看当前 checkout 的 `AGENTS.local.md` 与 `svc.local.json`。Git 忽略这两个文件；在新工作树找不到时，可从 `git worktree list` 定位主 checkout 查看本机指引。运行描述与凭据属于各自工作树。
- 同一逻辑出现第三次再提取；常用包入口由 `__init__.py` 导出。

## Governance And Workflow

独立任务、堆叠 PR、测试和发布遵循[本仓贡献指南](CONTRIBUTING.md)、[组织 Git 治理](https://github.com/InKCre/.github/blob/main/GOVERNANCE.md)与[组织验证政策](https://github.com/InKCre/.github/blob/main/TESTING.md)。疑似安全问题走[私下报告](SECURITY.md)。

<!-- svc:begin -->
## SVC

Use `svc --help` or `svc <command> --help`.

- `svc status`: inspect project state
- `svc dev`: manage declared development targets

If `AGENTS.local.md` exists, read it after this file. It is ignored local guidance; shared rules belong here.
<!-- svc:end -->
