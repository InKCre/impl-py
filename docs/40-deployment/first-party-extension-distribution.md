# Python 扩展发布与恢复

运行进程与其已加载制品要能核对。替换制品前确认原运行处在可安全退出的位置；重新启动后以实际目标版本和能力为证据。安装或重启失败时保留可恢复的选择与诊断。回退发布须验证旧分发仍能读取已接纳资料。

按[共享扩展发布纪律](../_shared/20-product-tdd/extension-release-and-installation.md)及[文档发布规则](../_shared/20-product-tdd/extension-documentation-hosting.md)处理可交付制品。

## 核对宿主兼容范围

在仓库根目录运行 `pdm run check:extension-sdk origin/main`。也可将 `origin/main` 换成本地已有的提交或标签。PR 检查会自动使用目标分支的基准提交。

命令读取该提交的 [Python Host SDK 版本](../../app/version.py)，只对各自 `pyproject.toml` 中 `host-sdk-version` 包含此版本的扩展做类型检查。Pyrefly 优先读取旧宿主的接口，扩展使用当前工作树的源码，忽略上次打包留下的 `build/`。无需切换分支或启动数据库。

如果扩展引用了旧接口中不存在的方法，先核对是否需要这个依赖。确实需要时，给新增能力分配未被主线占用的 SDK 版本，并同步调整依赖它的扩展下限和变更说明。调整后分别用旧宿主提交和已提交的新宿主运行检查。静态检查只覆盖指定版本，仍需验证实际 wheel 的加载、启停和旧数据读取。

## 本地构建和检查

先按[开发环境准备](../../CONTRIBUTING.md#development-setup)安装。已有工作树提示缺少 `inkcre_extension_toolkit` 或 `wheel` 时，重新运行 `bash scripts/automation/repository_check.sh prepare core`。

- 运行 `pdm run check:extension-wheels` 构建全部第一方扩展，检查完成后清理临时产物。
- 需要拿到包时，运行 `pdm run build:extension-preview --extension rss --output .runtime/rss-preview`。按扩展目录名选择，省略 `--extension rss` 会构建全部扩展。指定一个不存在的输出目录，成功后按其中 `extensions.json` 的 `artifact` 找到可安装的 wheel。

两条命令和交付流程都从当前源码的临时副本构建，包含本地源码修改，忽略旧的 `build/`、`dist/` 和 `*.egg-info/`。交付使用 `wheels/` 下已写入扩展身份且核验通过的包。`raw/` 下的是写入前的中间产物。构建失败不会留下半套输出，可以用原命令重试。

## 声明配置和状态

从 Python Host SDK 0.3.25 起，直接继承 `app.business.extension.ExtensionBase` 的扩展在泛型参数中声明模型。类型检查器和宿主使用同一份声明。

```python
class Extension(ExtensionBase[MailExtensionConfig], ext_id="mail"):
  ...

class Extension(ExtensionBase[TwitterExtensionConfig, TwitterExtensionState], ext_id="twitter"):
  ...
```

省略第二个类型时使用 SDK 的空状态。直接继承未带参数的 `ExtensionBase` 默认使用空配置和空状态。`SourceBase[Config]` 和 `SinkBase[Config]` 同样读取各自的配置模型。

先升级宿主，再安装采用新写法的 wheel。扩展的 `host-sdk-version` 下限至少为 `0.3.25`，旧宿主可能把只写在泛型中的配置当作空配置。新宿主仍接受旧 wheel，显式传入的 `config_cls` 和 `state_cls` 在运行时优先。要让类型检查器识别自定义状态，请使用两个泛型参数。

扩展能直接使用最低宿主版本已提供的接口。例如 GitHub 从 0.3.25 起直接扫描图记录，Telegram 直接用 `WritableStorage.prepare_write`。提高版本下限时，检查并删除仅为更老宿主保留的分支。存量数据仍可能来自旧版，读取旧数据的规则要单独验证。

处理图记录时，`inkcre_core.schemas.info_base.row_id(row)` 返回块或关系的整数 ID。新建对象在写入前可能还没有 ID，此时调用会报错。按 ID 查多条记录可用 `await uow.blocks.get_many_indexed(ids)` 或 `await uow.relations.get_many_indexed(ids)`，不存在的 ID 不出现在结果中。需要加锁时在同一个工作单元内传 `lock=True`，完成读写后再退出。

做整批统计时，可以像[会计扩展](../../extensions/accounting/graph.py)一样直接读取需要的字段，减少数据库传输和内存开销。

| 需要的数据 | 0.3.25 起提供的接口 |
| --- | --- |
| 指向某块的来源编号、解析器和原始正文 | `uow.blocks.get_incoming_contents(target, relation, resolvers=names)` |
| 每个来源的原始正文和按关系名分组的目标 | `uow.blocks.content_with_targets(ids, prefix)`，按字面前缀匹配 |
| 按关系名、来源编号分组的目标编号 | `uow.relations.outgoing_targets(ids, *names)`，按完整关系名匹配 |

这些异步接口返回存储的文本和编号。外部文件的正文仍要通过存储服务读取。目标编号按关系 ID 升序排列，重复关系保留，没有目标的关系不计入列表。批量替换正文用 `await uow.blocks.update_contents({block_id: text})`。调用方仍要负责业务锁，例如会计扩展先锁定账簿。编号不存在时让异常传出工作单元，整批回滚。

## 声明输入和能力

同一版本的 SDK 也支持在执行器上声明各自的输入。以 [Mail](../../extensions/mail/source.py) 为例。

```python
class Source(
  SourceBase[MailSourceConfig, MailCollectConfig, MailBackfillConfig],
  SearchableSource[MailSearchInput],
):
  ...
```

- Source 的三个参数依次为实例配置、采集输入和回填输入。只给实例配置时，采集接受空对象并拒绝未知键，默认不支持回填。搜索单独声明。旧 wheel 的 `collect_config_cls`、`backfill_config_cls` 和 `search_input` 仍可用。
- 自定义 Job 在 `JobHandler[P]` 上声明参数，保留字符串 `job_type`、说明和超时，省去 `parameters_model`。AI 方言用 `AIDialectAdapter[Config]` 声明配置。旧式显式模型应与声明一致或为其子类。
- `AgentManager.tool` 以处理器唯一的 Pydantic 参数发布 Schema。移除 `input_model_factory`、`cache_by_input_model`。若输入随所选资料变化，在调用时查当前类型并验证参数，见[注册、解码与执行](../30-unit-tdd/business-pipeline-and-authority.md#注册解码与执行)。
- `get_solved_content` 和文本读取默认只用已有资料。自定义读取方法的 `materialize_missing` 布尔参数也应默认 `False`。调用方显式传 `True` 时才向来源补取或启动模型。单独的 `refresh=True` 只重读。不要把授权放在资源 URI 中，打开资源时会忽略该参数。
- 一份 JSON 就是全部解析结果时，用 `JSONResolver[Content]`。默认直接解码内联内容，设 `decode_inline = False` 可推迟到首次读取。存储指针始终在取回内容后解码。泛型中间类用 `rso_type=None` 跳过注册，具体类再指定 ID 和模型。需要读取关系或处理多种表示的解析器继续自行实现。
- 文本和标签都只依赖这份 JSON 时，可直接继承 `DocumentResolver[Content, str]`，实现同步的 `text_from(self, content)` 和 `label_from(self, content)`。允许没有正文时，第二个参数用 `str | None`。[GitHub](../../extensions/github/resolver.py) 和 [RSS](../../extensions/rss/resolver.py) 各有一个例子。标签读取不会触发内容补采。普通阅读和词法检索需要不同文本时，仍自行实现 `get_text`。
- HTTP、MCP 和 Agent 按具体解析器发现参数能生成 JSON Schema 的 `get_*`、`read_*` 方法。仅供本地读取的方法用 `local_methods = Resolver.local_methods | {"get_text", "get_label"}` 声明，见[邮件扩展](../../extensions/mail/resolver.py)。保留父类的集合，避免重新公开内部操作。用 `ResolverManager.get_method_contracts(解析器ID)` 核对实际清单。不要靠省略类型注解控制公开范围。
- 支持草拟图的 Resolver 声明 `Draftable[Input]`、`draft_description` 和 `create_graph`，也可继续用旧的 `draft_input_model` 指明输入。基类已移除返回 `None` 的 `create_block`、`create_graph` 占位方法。需要判断能否草拟时，请向 `ResolverManager` 查询当前能力，避免依赖基类属性是否存在。

### 谁发布扩展目录

冷启动和热启用使用同一个 `on_start_async`。在 `_init_sources` 中导入 Source，并等待 `super().on_start_async(app)` 发布本扩展的来源类型。自定义任务在导入处理器后等待 `JobManager.sync_job_types()`。启用挂钩内的同步只发布本包的类型，其他已导入但停用的扩展不会跟着更新。停用保留共享目录，其他 Peer 仍可能在使用。

检查原来只注册处理器、等整个服务启动后补写目录的自制扩展。现在要在挂钩中显式同步自定义任务，验证全新库和停用后重新启用两条路径。自定义存储用 `StorageManager.enable_extension_storage_async` 发布独有类型，内置 ID 保留给 Core。原先在脚本或测试里用 `StorageManager.setup_builtin_storages_async` 准备内置记录的调用改用 `db:init`。在宿主挂钩之外直接调用 SDK 的同步方法会发布本进程注册的自定义类型。请勿用它替代[部署方对内置记录的维护](database-contract.md#多台-peer-共享同一个目录)。

## 配置写入和版本选择

管理接口的 PUT 替换配置，PATCH 只浅合并提交的键。宿主锁定扩展记录后再合并并校验。运行中使用本机已加载的配置模型，未运行时使用该 Peer 已保存的 Schema（如有）。提交成功后更新本机运行实例的配置，其他 Peer 不会收到配置广播。

宿主不再把管理请求交给扩展的 `update_config_async`。升级前检查自定义扩展是否依赖这次回调执行额外操作。扩展仍可主动调用 SDK 保存配置，或在自己的业务入口同时修改配置和状态。Twitter 建议与宿主一起更新，旧版扩展在启动或查看设置时仍可能清理凭据不匹配的授权。需要断开账号时，请显式断开或在设置向导中确认更换应用。

安装时，共享扩展名称、昵称与本 Peer 的版本选择一起提交。数据库写入失败会一起回滚。此前已应用到 Python 环境的制品不会随数据库回滚，仍按安装流程处理进程重启。

[宿主测试](../../tests/test_extension_startup_provision.py)和部署使用同一个批量安装流程。旧测试传给 `ExtensionHost` 的 `release_client`、`registry_origin_resolver` 和 `distribution_consumer` 已移除。测试可以沿用 [ReleaseReader](../../tests/extension_releases.py) 提供发行记录，用 `wheels` 夹具模拟下载、依赖求解和写入失败。

### 定位依赖冲突

默认安装器把当前 Peer 已安装的其他包及版本交给 pip 作为约束。在线选择缺包版本时，先解析依赖，再暂停接单。只含 wheel 的计划会在暂停前下载远端依赖，核对 SHA-256，安装时按本地清单执行。私有源的索引地址和凭据沿用 pip 的配置。宿主忽略 `PIP_TARGET`、`PIP_REQUIREMENT`、`PIP_DRY_RUN` 等能改变安装目标和内容的环境变量。

按上文[构建 RSS](#本地构建和检查)后，可以离线检查当前工作树能否直接满足这个 wheel 的依赖。

```bash
pdm run python -m pip install --dry-run --no-index --only-binary=:all: .runtime/rss-preview/wheels/rss/*.whl
```

- 离线检查找不到新依赖时，核对目标 Peer 的包源和平台。若出现 `dependency conflict`，查看 pip 列出的要求，调整扩展依赖或选择兼容的宿主。不要直接在共享环境中降级。
- Python 应用仍预装 `pyjsparser`。Twitter 0.8.0 和 0.9.0 的间接依赖需要它，当前包源只提供源码包。支持这两个版本冷恢复期间请保留它。新版 Twitter 扩展已移除 Twikit，不再需要这条依赖链。
- 冷恢复仅安装 wheel。在线选择保持对源码依赖的支持，这类计划在安装时仍由 pip 根据同一组版本约束解析和构建，可能需要网络。即便只做[元数据准备](https://pip.pypa.io/en/stable/reference/build-system/#metadata-generation)，构建后端也可以运行代码。仅选择可信发布者和包源。
- `artifact hash mismatch` 表示下载内容与计划不符。检查制品与镜像同步状态，不要跳过摘要校验。面向调用者的诊断不回显可能带凭据的 pip 日志。

### 取消安装后怎样恢复

先查目标 Peer 的扩展状态，核对版本、来源、`operation`、`error` 和 `restart_required`。请求中断后不要从客户端超时推断安装结果。下载和安装都要等当前线程退出才清理临时目录。

| 取消发生在哪一步 | Peer 接下来的行为 |
| --- | --- |
| 下载中 | 结束下载后丢弃临时文件，继续服务。可以重新选择。 |
| 暂停接单中 | 后台工作可能已关闭，按最后保存的选择重启。 |
| 已应用但还未保存选择 | 请求重启。重新连接后先核对已保存的选择，磁盘上的包可能已经改变。 |
| 应用失败 | 保持暂停。根据错误修复 Python 环境，重启后再核对版本和启用状态。 |

Python Host SDK 0.3.25 提供 [`finish_in_thread`](../../inkcre_core/utils/threads.py)。仅当后续清理要关闭当前线程还在使用的资源时才需要它，例如 [IMAP 收取](../../extensions/mail/adapter.py)用完连接才能退出。调用者仍会收到取消，等待时间受底层同步操作影响，网络操作应自行设置超时。

## 热停用和冷恢复

容器启动时，服务在接单前核对已启用的扩展，在独立进程运行 pip。包已齐备就继续加载。安装写入过环境或写入中途出错时，先更换解释器，再按库里最新的选择恢复。个别包无法安装时，可在扩展状态中查看原因。`/readyz` 的 `provisioning_completed` 是本次准备的进度，不能用来判断安装成功与否。

在准备期间停止服务，已经进入的批量安装会先结束，再清理临时目录。若容器被强制终止，重启后要核对实际安装版本和启用状态。无需维护独立的准备进程或进度文件。

已安装且与已导入代码一致时，启用、停用和再启用可以在当前解释器完成。扩展持有的连接和后台任务应在 `on_start_async` 与 `on_close` 中管理。服务运行中挂载 HTTP 路由不会重新执行应用的 ASGI 启动流程。

[热停用](../../tests/test_extension_participation_lifecycle_races.py)先拒绝本机新收到的扩展 HTTP 请求、采集、回填、扩展 Job、来源搜索和[媒体取材](../30-unit-tdd/media-retrieval.md#启用和停用)，再等待已经接纳的工作。扩展通过 Runtime 注册的 FastAPI 路由在启动尚未确认、停用等待期间返回 503，撤回后返回 404。请求会用原实例完成响应和 FastAPI 后台任务。扩展自行创建的后台任务仍由扩展负责。若等待超出 Peer HTTP 超时预算，管理请求返回冲突，原实例继续接单。安装改写了共享环境时仍需要切换解释器。

若状态里出现 `Could not configure the Peer Extension Registry`，依次检查当前 Peer 的 `extension_registry_url`、部署配置 `extension.registry` 和进程的 `EXTENSION_REGISTRY_URL`。三者按此顺序取第一个已设置的值，地址只填协议、主机和可选端口，例如 `https://registry.example.org`。修正后，已安装的扩展可以再次发起启用。缺少安装包时，重新执行环境准备。冷启动的准备和加载阶段各自按需读取一次配置，注册表配置错误不会阻止选自 GitHub 的扩展独立恢复。

对启用中、尚未标明发行类型的旧选择，冷启动先核对注册表中的精确版本。确认可用后，在版本与启用意图仍匹配时写回 Python 类型，沿用该次核验结果检查本地安装包。缺包时保留已确认的类型，本次不启动扩展。已停用的旧选择可直接取消。

停用后仍可能显示已加载版本。冷启动仅在本 Peer 保有精确的 Python 选择、已保存配置 Schema 且存在对应历史 Block 时，尝试恢复[已审查版本](../../app/version.py)的本地解码器。宿主核对包身份与导入路径，GitHub 选择还需匹配第一方仓库和本机来源记录。该路径不会自动下载或启用扩展。

第一方 wheel 的入口类直接定义了 `_init_resolvers` 时，`pdm run check:extension-wheels` 和预览构建会提示尚未审查的新版本。首次提供读取能力也会提示。检查从 wheel 里读取入口类定义，不导入扩展，不会自动放行。提示写到标准错误，构建可以继续。未列入清单、已取消选择、第三方制品或本地缺包时，部署方须保留其他兼容的读取方式。

审查时按以下顺序验证。

1. 核对实际 wheel 的来源、入口模块、包初始化和 `_init_resolvers`。旧包中动态生成的类可能由最近的扩展基类确定归属，需在冷启动中核对每个 Resolver 的实际归属。新建的动态类应在类字典设置 `__module__`，以便宿主识别归属。
2. 在临时库中保留旧版写入的内容，停用该扩展并重启。检查原文、标签、图关系与历史格式。缺少附件或全文时不得启动远端补采，采集任务、写入能力和外部入口应保持关闭。
3. 只有核验通过的精确版本才加入 `REVIEWED_READERS`。保留仍需支持的旧版，分别用各版 wheel 复测。在部署前记录版本、制品摘要、样本来源和结果。
