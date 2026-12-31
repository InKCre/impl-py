# InKCre CLI

`inkcre-cli` 是 InKCre 的管理工具，供部署维护者和获授权的 Agent 配置连接、管理扩展与来源、运行任务和检查信息库。资料读写命令用于维护和排查问题。日常收发邮件、管理日程和联系人等完整工作流由相应的应用或兼容客户端提供。

使用已获准的部署连接。从命令行自身的帮助获取当前版本的操作。先确认选中的环境再发出写入。

用 `inkcre-cli extension list` 查看扩展名和别名。确实需要核对配置时，用 `inkcre-cli extension config get <namespace/name>`。`source`、`sink`、`peer` 和 `config` 也可以先 `list` 再按标识 `get`。详情可能含明文凭据，请勿直接粘贴到工单或日志。

清单和写入回执由服务端生成。升级到支持精简清单的 Core 后，脚本要从单项详情读取配置。连接旧版 Core 时，即使只执行 `list`，输出也可能包含密钥。

用 `inkcre-cli recall 关键词 --mode lexical --limit 50 --json` 读取一页。把结果中的 `next_cursor` 用作下一次的 `--cursor`，保持检索词、模式、执行 Peer 和筛选条件一致。首次查询可以同时选两种模式，后续按各自的游标分别查询。老版 Core 可能只返回首批结果且不提供游标。

用 `inkcre-cli extension upgrade <namespace/name> --version <版本>` 升级已选择的 Extension。版本与来源已一致时直接返回。原来启用的 Extension 会短暂停用，命令会等到新版本运行。原来未启用时只更新选择。

省略 `--source-repository <URL>` 和 `--registry` 时沿用当前来源。`--peer <Peer ID>` 指定目标 Peer，需要接入的 Core 支持转发 Extension 状态查询。`--timeout-seconds` 调整总等待上限（默认 300 秒）。中途失败时，可按报错中的状态和命令继续处理。

[用户指南](https://inkcre.dev/guide/connect-cli) · [独立开发验证](docs/development.md)

用 `inkcre-cli upload <文件> [更多文件…]` 上传本机文件。每项返回文件块 ID 或错误，可使用 `--json` 获取结构化结果。文件大小上限为 16 MiB。
