# InKCre Python Implementation

这个仓库交付 Python SDK（`inkcre-core`）、运行 HTTP Peer 的 App、独立的 `inkcre-cli` 和第一方 Python 扩展。它维护所有 Peer 共用的数据库 schema 和迁移。Web App、原生 App 和 Python Peer 通过同一个信息库协作。

## Quickstart

### Self-host an InKCre instance

在 GitHub 上 fork 本仓即可自部署。选择 [Heroku + Neon](docs/40-deployment/heroku-neon-self-host.md) 或 [Render + Neon](docs/40-deployment/render-neon-self-host.md)，按对应指南配置凭据、运行工作流并检查可用性。

### Develop locally

从 checkout 初始化合同与开发依赖：

```bash
git submodule update --init --recursive
pdm install -G app -G dev --frozen-lockfile
pdm run doctor
```

需要与 Web App 联调时，按[开发环境](docs/40-deployment/development-environment.md)启动包含 PostgreSQL、Python Peer 和 PostgREST 的整套环境；该页也说明如何对已初始化的数据库单独运行 Python。选择本地检查、隔离数据库回归或 PR Preview 验收，见[贡献指南](CONTRIBUTING.md#验证改动)。

## 独立 Python SDK

`pdm build` 构建 `inkcre-core` wheel。调用方用自己的数据库连接创建 `Core`，即可通过 `inkcre_core` 进行领域操作。示例、异步绑定、引擎所有权与关闭顺序见 [SDK 使用指南](inkcre_core/README.md)。从包索引阅读时可进入[源码仓库](https://github.com/InKCre/impl-py)。

## Documentation

- 管理已运行的 Peer 或使用扩展：[CLI](cli/README.md) · [扩展使用与开发](extensions/README.md)
- 找到产品契约、Python 实现设计或部署手册：[文档索引](docs/index.md)
- 在本仓修改代码与文档：[贡献指南](CONTRIBUTING.md) · [Agent 入口](AGENTS.md)

## Generated artifacts

HTTP 接口见 [OpenAPI schema](docs/openapi.json)。路由有变时用 `pdm run python scripts/generate-openapi.py` 重新生成。生成过程只需导入服务。见[运行生命周期](docs/40-deployment/runtime-orchestration.md)。

## Security

安全报告使用[私下报告入口](SECURITY.md)。权限模型见[共享安全边界](docs/_shared/20-product-tdd/security-boundary-model.md)和 [Python 实现](docs/30-unit-tdd/security-model.md)。
