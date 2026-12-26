# Python 扩展发布与恢复

运行进程与其已加载制品要能核对。替换制品前确认原运行处在可安全退出的位置；重新启动后以实际目标版本和能力为证据。安装或重启失败时保留可恢复的选择与诊断。回退发布须验证旧分发仍能读取已接纳资料。

按[共享扩展发布纪律](../_shared/20-product-tdd/extension-release-and-installation.md)及[文档发布规则](../_shared/20-product-tdd/extension-documentation-hosting.md)处理可交付制品。

## 声明配置和状态

从 Python Host SDK 0.3.22 起，直接继承 `app.business.extension.ExtensionBase` 的扩展在泛型参数中声明模型。类型检查器和宿主使用同一份声明。

```python
class Extension(ExtensionBase[MailExtensionConfig], ext_id="mail"):
  ...

class Extension(ExtensionBase[TwitterExtensionConfig, TwitterExtensionState], ext_id="twitter"):
  ...
```

省略第二个类型时使用 SDK 的空状态。直接继承未带参数的 `ExtensionBase` 默认使用空配置和空状态。`SourceBase[Config]` 和 `SinkBase[Config]` 同样读取各自的配置模型。采集、回填命令有独立的输入，仍用 `collect_config_cls` 和 `backfill_config_cls` 声明。

先升级宿主，再安装采用新写法的 wheel。扩展的 `host-sdk-version` 下限至少为 `0.3.22`，旧宿主可能把只写在泛型中的配置当作空配置。新宿主仍接受旧 wheel，显式传入的 `config_cls` 和 `state_cls` 在运行时优先。要让类型检查器识别自定义状态，请使用两个泛型参数。

## 配置写入和版本选择

管理接口的 PUT 替换配置，PATCH 只浅合并提交的键。宿主锁定扩展记录后再合并并校验。运行中使用本机已加载的配置模型，未运行时使用该 Peer 已保存的 Schema（如有）。提交成功后更新本机运行实例的配置，其他 Peer 不会收到配置广播。

宿主不再把管理请求交给扩展的 `update_config_async`。升级前检查自定义扩展是否依赖这次回调执行额外操作。扩展仍可主动调用 SDK 保存配置，或在自己的业务入口同时修改配置和状态。Twitter 建议与宿主一起更新，旧版扩展在启动或查看设置时仍可能清理凭据不匹配的授权。需要断开账号时，请显式断开或在设置向导中确认更换应用。

安装时，共享扩展名称、昵称与本 Peer 的版本选择一起提交。数据库写入失败会一起回滚。此前已应用到 Python 环境的制品不会随数据库回滚，仍按安装流程处理进程重启。

## 热停用和冷恢复

已安装且与已导入代码一致时，启用、停用和再启用可以在当前解释器完成。停用先拒绝本机新的采集、回填、扩展 Job 与来源搜索，再等待已经接纳的工作。若等待超出 Peer HTTP 超时预算，管理请求返回冲突，原实例继续接单。安装改写了共享环境时仍需要切换解释器。

停用后仍可能显示已加载版本。冷启动仅在本 Peer 保有精确的 Python 选择、已保存配置 Schema 且存在对应历史 Block 时，尝试恢复[已审查版本](../../app/business/extension/main.py)的本地解码器。宿主核对包身份与导入路径，GitHub 选择还需匹配第一方仓库和本机来源记录。该路径不会自动下载或启用扩展。

发行新版本前，核对包初始化及解码器钩子，并用实际 wheel 验证旧内容可读、不会注册执行入口或触发远端取材，再更新 `_REVIEWED_READERS`。未列入的版本、第三方制品、已取消选择或缺少本地制品时，部署方须保留其他兼容读取分发。此限制仅用于停用时自动加载解码器。
