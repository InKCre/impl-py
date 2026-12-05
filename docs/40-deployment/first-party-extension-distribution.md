# First-Party Extension Distribution

## 选择来源、准确版本和目标 Peer

选择 GitHub 发行时，向 `inkcre-cli extension select` 传 `--source-repository https://github.com/OWNER/REPO`。宿主按版本读取发布者的 GitHub Release 并安装兼容的 wheel。省略来源沿用当前选择，`--registry` 指定使用部署 Registry。共享格式见 [发行与安装契约](../_shared/20-product-tdd/extension-release-and-installation.md)。

Python Host 通过 Registry 消费第一方或第三方发布的精确 Python Distribution。单次操作按执行 Peer 的 `extension_registry_url` override、共享 `extension.registry` 配置、App 的 `EXTENSION_REGISTRY_URL` fallback 解析一次 Registry 地址。Release 和 wheel 下载共用这个地址快照。共享目录与每 Peer 来源分别适用于部署默认和受控验收；设置 preview fallback 后仍需检查上层是否有覆盖。字段和优先级见 [Registry 配置实现](../../app/business/extension/config.py)。

同一 Extension 在 `extensions` 中有一行，持有共享配置和业务状态。该行的 `installations` 保存各 Peer 自己选择的分发、版本、来源、启用意图及所选发行的配置 schema。第一方身份也通过选择建立。安装选择、已加载版本与运行状态分别查看。另一个 Peer 可以运行同一 Extension 的不同版本或不同分发。格式和协议见 [Hub](../_shared/20-product-tdd/extension-release-and-installation.md)。操作命令见 [CLI 扩展管理](../../cli/README.md#管理扩展)。

新选择要求精确 published Release。已经选中的 exact yanked Release 可启用或冷恢复，并记录告警；Registry 不可达、blocked 或产物缺失会保留持久启用意图并报告失败。已安装 wheel 仍需通过当前精确 Registry 记录，项目、标准 entry point 和 Host SDK 都须匹配。用 Registry 名称的 slug 作为运行时身份，Python 入口点名按下划线归一为连字符后须与 slug 匹配。损坏或冲突的安装记录明确失败。旧参与记录只尝试解析其原始精确版本。选择、卸载选择和运行路径见 [Host](../../app/business/extension/main.py)。

## 环境应用与冷启动

缺少已选的精确版本时，Host 先下载并验证 wheel，然后暂停 Peer、排空 Job 和调度回调并关闭 Extension，再通过 Runtime SDK 把 wheel 应用至同一 Python 环境。下载遵循同源的 PEP 503 Simple index；应用使用该解释器的标准 pip，依赖可能从配置的包索引解析，并改变其他 Extension 共用的包。应用阶段失败时保留暂停状态，不能凭报错确认环境已回滚。请按状态和日志确认实际安装结果。成功后通过新进程重载类，停用不卸载已经 import 的类。

更换选择之前先停用该 Peer 的参与；其他 Peer 不阻挡其更换。版本变化使旧配置 schema 失效，新版本实际启动后发布新 schema。冷启动只恢复该 Peer 启用的精确选择。某个分发无法取得或启动时，Host 记录该扩展的失败并继续恢复其余扩展。共享 Python 环境应用失败时仍暂停。运行时入口是[容器命令](../../scripts/container.py)，宿主行为与网络路径由 [Host](../../app/business/extension/main.py)、[分发 consumer](../../app/business/extension/distribution.py)和根依赖清单中固定的 [Runtime SDK](../../pyproject.toml)落实。

## 第一方 wheel 交付

[扩展作者入口](../../extensions/README.md)提供 wheel 与发布意图示例。项目的 `pyproject.toml` 拥有 Python 分发版本，Host SDK 版本从 [`app/version.py`](../../app/version.py)读取。功能 PR 提交 project-local fragment，独立 [Release PR](../../.github/workflows/release-pr.yml)准备版本和 changelog。该 PR 合并后，[官方 wheel 工作流](../../.github/workflows/extension-publish.yml)根据版本变化独立发布 Python 分发；与 App 镜像发布和其他原生分发各自推进。

生产与 Preview 都验证发现到的 producer 并先 finalize wheel。`.dist-info/inkcre-extension.json` 是已安装记录的一部分，Registry association 不能替代它。受信 PR 发布的是隔离的静态 Registry facade，提供精确读取、Simple index、wheel 和 metadata，候选构建先于凭据注入。交付命令成功表示已交付，边缘读取与业务验收另行确认。详见 [Preview](heroku.md#pull-request-previews)、[构建检查](../../scripts/extension_distribution.py)和[发布脚本](../../scripts/automation/extension_publication.sh)。

生产工作流捕获准确 wheel、源码、元数据和 digest 前，确认该 producer 的 artifact inputs 未被后续 `main` 改动。捕获后的重试复用原候选。手动 dispatch 仅用于尚不存在的精确版本；恢复已保存的发布候选须重跑原执行失败的 publish job，沿用同一 build identity。候选无法取得时，需要核对 Registry 已保存的 Release 和本次素材；修复已发布产物要发新版本。发布准入仍要求官方仓库和受保护主线，fork 使用自部署工作流。

仓库分发由发布任务把已保存 wheel 附到官方仓库的 Release，首发可通过 `INITIAL_ONLY` 为一个 producer 补齐。用户文档随发行 tag 放在 producer 的 `docs/user`。预览及旧版本仍可按已有 Registry 记录恢复。

## 发布已有版本的使用文档

从 Registry 发现准确的原生发行版和 scope。[文档发布工作流](../../.github/workflows/extension-documentation-publish.yml)以已发布分发为目标。Python 可发布该 producer 下的 scopes，面向 Module Federation 的操作只从本仓发布 `global`。要让两种参与的扩展卡片都发现同一 `global` 指南，需分别对两个准确原生坐标发布。静态站不进入 wheel 或 Core 路由；根据 Registry 返回的入口访问，别用管理 origin 拼接。scope 与恢复语义见 [Hub 文档合同](../_shared/20-product-tdd/extension-documentation-hosting.md)。

先保留已验证的上传候选，失败后重跑原 publish job，避免重新生成 snapshot identity。发布流程与候选保留时限见[工作流](../../.github/workflows/extension-documentation-publish.yml)。线上文档托管依赖 Registry 管理的相应域名与 Host 校验；DNS/TLS 成功不足以确认某个版本的 scope 已发布。

## Async Host compatibility window

升级时对照准确 wheel 的 Host SDK 范围和 [App 当前提供的版本](../../app/version.py)。异步 Host 要求 await 配置与状态操作；行锁内 transform 保持同步，数据库责任见 [Extension Host 目录指南](../../app/business/extension/AGENTS.md)。Registry 读取和 wheel 下载在数据库作用域之外。更改 wheel 声明的兼容范围需要新发行版，不能修改已发布记录。

Host SDK 0.3.7 支持扩展在启用和停用时登记及撤回本 Peer 的 Storage handler。Google Drive 分发要求 `>=0.3.7 <0.4.0`。
