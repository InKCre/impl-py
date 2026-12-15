# Python 扩展宿主审计

2026-12-12，在 impl-py `d6aa9ee` 上核对。结论供[设计评审](design.md)使用。实验对准本地 Python Peer，未对线上部署作判断。

## 停用后的两种相反结果

同一个 Peer、同一个数据库、同一个已停用的 GitHub 选择。进程是否曾经启动过这份制品，改变了它能做的事。

| 场景 | enabled / running | loaded_version | 新提交的采集 Job | 已有账号 Block |
| --- | --- | --- | --- | --- |
| 已启用后热停用 | false / false | 0.3.2 | 本机领取并完成，调用适配器 1 次，写入 1 个 Block 和账号状态 | 能读出标签 |
| 保持停用，换新解释器 | false / false | 空 | 本机拒领，仍为 pending | 原始数据还在，解析标签报 UnknownResolverError |
| 在后一进程单独调用 SDK 的 load_decoders | false / false | 宿主未参与这次加载 | Source 类仍未注册，本步没有再跑 Job | 读出同一账号标签，runtime_active 为假，Peer 入口增量为 0 |

**第一行的 Job 是在 disable 成功返回后才创建的。** 这排除了正在收尾的旧任务。重启后 Job 仍可提交也符合多 Peer 的分工。单独加载解码器是探索性实验，仅验证了这个 wheel 的账号标签。

### 怎么复现

1. 使用独占的 PostgreSQL 17 + vector，按开发配置初始化空库。用 Python 3.12 构建本仓 [GitHub](../../extensions/github/pyproject.toml) 纯 Python wheel，经 `inkcre-ext python wheel finalize` 和 `scripts/extension_distribution.py verify-wheel` 后仅安装到临时环境。锁定的扩展运行库为 `inkcre-extension-runtime-core-py==0.2.0`。确认模块文件来自该环境的 site-packages。
2. 绑定真实 Core、SQL 存储与 FastAPI，使用已安装记录生成本地 Release 查询结果。经宿主选择并启用 `inkcre/github@0.3.2`，创建 `extensions.github.stars.Source`，再停用。另起进程分别验证冷态停用和启用恢复。后者能恢复准确版本和配置 Schema。
3. 在已停用的选择上重新启用再停用，断言两个状态均为假。用只含一个账号的固定快照替代 `GitHubGraphQLAdapter.fetch_snapshot`。启动 JobManager，创建并执行 `core.source.collect.v1`，核对 Job 终态、适配器次数、Block 和 Source 状态。换新解释器，执行 `start_enabled` 后对同一 Source 创建另一个 Job 对照。
4. 在冷态停用时读取上步 Block。用已发现的 Distribution 构造 `DistributionModules`，依次调用 `load(ExtensionBase)`、`load_decoders()`、`assert_origins()`。重读同一 Block 并核对 Source 注册、运行状态和入口。

本地查询替身和账号快照隔离了外部服务。未向真实账号发请求，未验证公网下载、在线 pip 安装、操作系统进程交接或用户端界面。

### 根因

- [SourceBase 与 SourceManager](../../inkcre_core/business/source/main.py#L52) 在定义子类时把类放进进程级表。实例缓存另属 [Core](../../inkcre_core/context.py#L69)。SDK 的 `publication.py` 撤回路由、入站能力和公开入口时保留类注册。再次 import 已缓存模块也不会重跑类定义。
- [通用采集与回填](../../inkcre_core/business/source/job.py#L46) 通过类存在性或回填配置判断能否执行。[JobManager](../../inkcre_core/business/job.py#L317) 先判定再异步领取。停用后类仍在，缓存实例也能直接返回。回填与[实时来源搜索](../../inkcre_core/business/source/main.py#L244)有相近风险，这两条路径没有实跑。清空缓存或只在列表里隐藏 Source 都不足以解决。
- [宿主恢复](../../app/business/extension/main.py#L1026) 跳过已停用选择。旧进程留下的 Resolver 在新进程中不存在。[本仓业务边界](../../docs/30-unit-tdd/business-pipeline-and-authority.md#L9)要求执行扩展停止后资料仍可解释。[知识能力合同](https://github.com/InKCre/docs/blob/366309f9c63c640b1ce70a7bfcff5fb7cf178f8b/20-product-tdd/knowledge-capability-contract.md) 要求保留可用的读取分发。一次本机解析失败不能证明整个部署都无法读取。

## 其他复现实验

| 操作 | 观察 | 原因或证据边界 |
| --- | --- | --- |
| 运行中再次选择同一来源、版本、分发 | 仍在运行，原有 config_schema 变空。停用再启用后恢复 | [select_participation](../../app/business/extension/state.py#L250) 每次清空 Schema。[复用运行实例](../../app/business/extension/main.py#L822)不会重新发布 |
| 两个宿主实例分别 PATCH 同一共享配置 | 初值为空。A 读后挂起，B 写 y，A 再写 x。两次方法均成功，数据库只剩 x | [patch_config](../../app/business/extension/main.py#L571) 在宿主本地锁内合并，[存储](../../app/business/extension/state.py#L173) 拿行锁时只剩整对象写入。用同库、不同 Peer ID 和未运行的扩展，未跨网络 |
| 在已导入的启动过程中让 Schema 写入抛 RuntimeError | 选择仍启用，未运行，loaded_version 为空。解码器仍可用，采集 can_handle 仍为真。取消故障后可重试 | [宿主](../../app/business/extension/main.py#L841) 在启动成功后才记版本。SDK 0.2.0 的 errors.py 查找 app.schemas.extension 缺失的 ExtensionModelNotFoundError，外层收到 AttributeError，原始异常仍在上下文 |
| 首次选择尚未落库的扩展，注入下载失败 | 调用收到 ExtensionAcquisitionError，宿主记录 failed，按名查询返回空列表 | [status](../../app/business/extension/main.py#L225) 只枚举已落库的共享身份。失败发生在 ensure 之前，没有可伪装为安装成功的行 |
| 零个已启用选择，走容器的准备分支 | 真实准备子进程成功，父进程请求重启 1 次 | 直接运行 [bootstrap_when_database_is_ready](../../run.py#L257)，仅用计数器替代重启请求。未执行 execv，未计量停机时间 |

## 需要保留的差异和未实测风险

- [共享合同](https://github.com/InKCre/docs/blob/366309f9c63c640b1ce70a7bfcff5fb7cf178f8b/20-product-tdd/extension-release-and-installation.md) 区分部署级配置和业务状态、每个 Peer 的精确选择与启用意图、实际运行与对外可用性。[本仓发布纪律](../../docs/40-deployment/first-party-extension-distribution.md) 要求根据实际版本与能力判断恢复。
- [启动竞态测试](../../tests/test_extension_participation_lifecycle_races.py#L82) 对在线和冷恢复均看到启动钩子尚未返回时路由已响应。外部改为停用后，候选被撤回，路由返回 404，再启用恢复。这个测试用了替身制品和真实 ASGI、SQL。现状没有原子发布保证。
- [在线启用](../../app/business/extension/main.py#L981) 在最后一次核对前刷新 Peer。[刷新](../../inkcre_core/business/peer/main.py#L139) 包含多个步骤，异常可跳过最后核对。正常停用、候选失败和强制清理对异常的处理不同。以上由控制流判断，未注入真实租约失败。
- [在线应用](../../app/business/extension/main.py#L427) 与[启动准备](../../app/business/extension/main.py#L663) 都校验制品关联。只有后者比较应用前后其他既有包的版本。SDK 的 distribution.py 下载时限制依赖，安装时允许 pip 处理依赖。没有据此推断某次安装实际破坏了环境。
- [现有准备测试](../../tests/test_extension_startup_provision.py#L176) 覆盖精确选择、旧记录、GitHub 离线证明、来源不可用、版本变化、隔离暂存目录、环境保护和监听套接字交接。本轮在独占库执行 `pdm run python -m pytest -q tests/test_extension*.py --disable-warnings`，29 项通过。上述附加实验独立于这批测试。

## 第一方扩展覆盖面

按 11 个发行包的入口及关联行为做静态检查，只有 GitHub 运行了上述 wheel 实验。

| 入口 | 不能随宿主简化丢失的行为 |
| --- | --- |
| [GitHub](../../extensions/github/__init__.py)、[RSS](../../extensions/rss/__init__.py) | 导入注册、RSS 多个 Source、已有资料解码和 RSS 接口 |
| [Mail](../../extensions/mail/__init__.py)、[Telegram](../../extensions/telegram/__init__.py)、[Twitter](../../extensions/twitter/__init__.py) | 邮件按需取材、Webhook、公开入口、Peer 能力、OAuth 配置联动和媒体 Job。Twitter 还显式注册 Source |
| [CalDAV](../../extensions/caldav/__init__.py)、[Memos](../../extensions/memos/__init__.py)、[Google Drive](../../extensions/google_drive/__init__.py) | 写回、旧数据迁移、读取、路由、Peer 能力及存储的启动和关闭 |
| [Bilibili](../../extensions/bilibili/__init__.py)、[Local Files](../../extensions/local_files/__init__.py)、[Learn English](../../extensions/learn_english/__init__.py) | 只声明 Resolver 初始化的入口也构成用户可用功能 |

## 减量基线

| 范围 | 物理行 | 分支 | Any 引用 |
| --- | ---: | ---: | ---: |
| app/business/extension 下 10 个 Python 文件 | 1,952 | 172 | 64 |
| 其中 main.py | 1,102 | 118 | 39 |
| 其中 state.py | 361 | 22 | 25 |
| 其中 github_release.py | 226 | 24 | 0 |
| 另一个未合并的简化分支 b534d55，同一目录 | 1,930 | 160 | 50 |

main.py 的启动、停止及在线和冷恢复段（822–1067）共 246 行、36 个分支。制品准备和查找段（588–820）共 233 行、26 个分支。它们已共享部分实现，不能把全部行数预记为可删重复。

物理行取 splitlines，含注释和空行。Python AST 统计 If、IfExp、For、AsyncFor、While、ExceptHandler、match_case 和每个推导式过滤条件。Any 按 Name 和 Attribute 引用计数。简化分支独立于当前基线，未合并或重复记账。
