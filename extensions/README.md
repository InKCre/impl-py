<a id="inkcre-extensions"></a>

# 第一方扩展

## 使用扩展

从部署使用的 Registry 选择确切发行版和目标 Peer 支持的 Distribution。在目标 Peer 上选择版本并启用后，通过状态确认能力是否实际运行。需要在多个 Peer 上使用同一扩展时，逐个选择各自的分发。跨 Peer 的共享配置与逐 Peer 的启用状态遵循 [Extension 发布与安装合同](../docs/_shared/20-product-tdd/extension-release-and-installation.md)。命令行入口见 [CLI 扩展管理](../cli/README.md#管理扩展)。

使用已安装发行版时，从 Registry 打开该确切版本的 `global` 或对应分发文档。这里可查看当前开发版本的指南源文件：

| 任务 | 文档 |
| --- | --- |
| 把 InKCre 接到手机的日历、待办和联系人 | [CalDAV / CardDAV](caldav/docs/global/index.md)、[Python 配置](caldav/docs/python/index.md) |
| 采集邮件并阅读 newsletter | [Mail 采集配置](mail/README.md)、[Newsletter 阅读](mail/docs/global/index.md) |
| 让 Memos 客户端把笔记写入信息库 | [Memos](memos/docs/global/index.md)、[Python 配置](memos/docs/python/index.md) |
| 连接 X 账号、采集书签或使用 x-monkey | [Twitter](twitter/docs/global/index.md)、[Python 配置](twitter/docs/python/index.md) |
| 在 Python Peer 读取已从其他 Peer 同步的内容 | [B 站收藏](bilibili/README.md)、[本地文件](../docs/30-unit-tdd/local-files-extension.md)、[随手收集](../docs/30-unit-tdd/capture-extension.md) |

<a id="reference-units"></a>

## 开发 Python 分发

先选择该分发要提供的能力，比如采集、对外协议或读取已保存内容。参考只注册 Resolver 的 [B 站分发](bilibili/__init__.py)、同时提供 Source 与普通 REST 的 [RSS 分发](rss/__init__.py)，以及自带协议认证的 [CalDAV 分发](caldav/__init__.py)。产品与跨分发合同见 [Hub](../docs/_shared/20-product-tdd/)，Python 应用内的依赖方向见[业务边界](../docs/30-unit-tdd/business-pipeline-and-authority.md)。修改本目录前读[目录指南](AGENTS.md)。

## Package Shape

```text
extensions/<extension_id>/
  __init__.py      ExtensionBase subclass and lifecycle composition
  schema.py        extension/source canonical config or content models
  source.py        optional SourceBase implementation
  resolver.py      optional exact resolver contract
  api.py           optional extension-owned HTTP surface
  pyproject.toml   Distribution identity, version, dependencies, and build metadata
  .changes/        feature fragments pending an independent Release PR
  CHANGELOG.md     generated Python Distribution release history
```

Dependencies admitted by an extension must also be frozen in the owning root profile/lock；an isolated extension lock
is not enough for the production artifact。

<a id="first-party-release-intent"></a>

## 构建与发布

参考 [RSS `pyproject.toml`](rss/pyproject.toml) 声明 wheel 入口、分发版本、依赖和 Host SDK 兼容范围。生产应用的依赖 profile 及冻结安装也纳入[交付验证](../docs/40-deployment/first-party-extension-distribution.md)。应用自身的 Host SDK 版本读取 [`app.version.CORE_VERSION`](../app/version.py)。

功能 PR 用根 Towncrier 配置在该扩展的 `.changes/` 中记录发布意图，由独立 Release PR 更新版本与 changelog。例如：

```bash
pdm run towncrier create --config towncrier.toml --dir extensions/rss +.changed.md
pdm run check:releases --base origin/main
```

轮子构建限制和发布校验由 [分发检查](../scripts/extension_distribution.py)及[发布脚本](../scripts/release.py)维护。版本化使用指南放在 `docs/global/` 或 `docs/python/`，按 [Hub 文档合同](../docs/_shared/20-product-tdd/extension-documentation-hosting.md)通过[文档发布工作流](../.github/workflows/extension-documentation-publish.yml)发布到对应发行版。

## 预览候选

在 Python 工作树构建实际要验收的 wheel。CI 和本地使用同一构建入口。

```sh
pdm sync --no-self --no-default -G extension-preview
pdm run build:extension-preview --extension rss --output /tmp/inkcre-rss-preview
```

分享时将 `extensions.json` 和 `wheels/` 一同复制到验收机器。清单中的路径相对于清单文件，`wheels/` 中已有完成元数据封装的 wheel 和对应 producer 清单。
用 [Toolkit 私有预览](https://inkcre.dev/developer/ecosystem/source-extension) 从清单生成静态目录，将它接入隔离的 Core，并通过精确版本选择、启用和重启后的实际运行验收。
需要同时试用 Web 分发时，把对应的 Module Federation 产物加入同一预览清单。

## Extension Lifecycle

```python
class Extension(
  ExtensionBase[ExtensionConfig],
  ext_id="example",
  config_cls=ExtensionConfig,
):
  @classmethod
  def _init_resolvers(cls):
    from .resolver import ExampleResolver  # noqa: F401

  @classmethod
  def _init_sources(cls):
    from .source import Source  # noqa: F401

  @classmethod
  def _register_apis(cls, router):
    register_api(router)
```

- 初始化 hook 登记进程内 class，数据库 catalog 由显式 bootstrap 对齐。启动时发布 API 路由等 active effects，停用时撤回这些效果。已登记的 exact Resolver decoder 保留在进程中，可继续解释之前持久化的 Block。更换已加载 wheel 需要重新启动进程。
- 配置完整验证和持久化由 [Extension Host](../app/business/extension/AGENTS.md)负责，扩展可以在启用前配置。

## Extension API Authentication

Extension routes inherit core peer JWT by default。An external protocol may deliberately request an auth-neutral root，
then make authentication visible on child routers：

```python
class Extension(...):
  @classmethod
  def api_dependencies(cls):
    return []

  @classmethod
  def _register_apis(cls, root):
    root.include_router(public_router)
    root.include_router(
      protocol_router,
      dependencies=[fastapi.Depends(require_protocol_token)],
    )
```

Do not add a global JWT path override or a core User model for one protocol。The extension owns only its bounded route
authentication；graph/database authority remains unchanged。

## Sources

A source owns native fetch/adapter/policy and maps information into blocks/relations through info-base managers or an
owning repository/application service。

- Config belongs to the source instance；long-lived cursor/validators belong to source state；one-run overrides and
  diagnostics belong to collect job。
- Manual and scheduled triggers create ordinary `PENDING` collect jobs and share the atomic-claim runner。
- [`collect(job, config)`](../inkcre_core/business/source/main.py) raises failures；the owning unit defines partial effects and state-advance boundary。
- Exact native identity outranks heuristic duplicate reduction。Do not fuzzy-overwrite uncertain graph state。
- 整理行为由调用方通过 [Organization](../docs/30-unit-tdd/organization.md) 显式发起。

## Resolvers

Resolvers interpret a block's hydrated content plus required direct relations。IDs are exact、namespaced and versioned，
for example `extensions.example.item.v1`。

Concrete resolvers must implement async `get_text()`。Unsupported capability raises
`UnsupportedResolverCapability`；supported-but-no-result returns `None`；unknown exact ID fails。`refresh` replaces a
local snapshot，while `materialize_missing` only permits an absent derivation。

复用[内置内容 Resolver](../inkcre_core/business/info_base/resolver/bootstrap.py)，原生业务元数据可保存在独立 Block 并用关系连接。

## Storage

查询某个部署可写的类型时，读取该部署的 `storage_types.writable`。要判断此 checkout 内置了什么，查看[内置目录](../inkcre_core/database_contract/profile.py)和[实际导入的 handler](../inkcre_core/business/info_base/storage/__init__.py)。某个 Storage 已有实例、另一种 Distribution 可用、某项新后端已有开发分支，都不足以说明这个 Python Peer 能写入它。

Storage handlers turn their opaque pointer into bytes；they do not classify content。Writable storage owns pointer
serialization and byte C/R/U/D。Application/source code calls the common create seam and persists the returned pointer，
without hard-coding PostgreSQL/S3/Nextcloud pointer grammar。

复用已有 [HTTP Storage](../inkcre_core/business/info_base/storage/http.py) 或 [PostgreSQL 字节 Storage](../inkcre_core/business/info_base/storage/postgresql.py)；媒体语义由 Resolver 解释。

扩展自有 Storage 使用 `extensions.<extension_id>.<type>` 类型 ID。Storage 子类声明 `register=False`，启用时调用 `StorageManager.enable_extension_storage_async()`，停用时调用 `StorageManager.disable_extension_storage()`。停用仅撤回当前 Peer 的 handler，共享目录记录继续支持其他已启用的 Peer。

各扩展的事务、身份和失败边界见 [Python 实现设计](../docs/30-unit-tdd/README.md)。
