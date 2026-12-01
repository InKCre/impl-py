# inkcre-cli

使用 `inkcre-cli` 通过 InKCre Python App 的 REST API 检索信息、读取 Resolver 内容或管理部署。准备目标部署的 REST 基址和用于 Peer JWT 签名的 `JWT_SECRET`，CLI 通过接入的 Peer 读取信息与提交 Job。

先将连接信息保存在只有自己可读的 `connection.json`，例如：

```json
{"base_url":"https://core.example.org","jwt_secret":"替换为部署的 JWT_SECRET"}
```

```sh
python -m pip install inkcre-cli
inkcre-cli --help
inkcre-cli connection set personal --input connection.json
inkcre-cli recall 'Agent 工具' --mode lexical --json
inkcre-cli get block:42 relation:8 --json
inkcre-cli resolver invoke block:42 --method get_solved_content
```

默认连接文件是
`~/.inkcre/cli/connections.json`；可用 `--connections-file` 指定隔离文件。
请使用 Python App 的 REST 基址。
首个连接自动成为默认连接；`connection use personal` 修改默认值，`--connection NAME` 只选择本次接入。

`--help` 离线可用；有结构化输入的命令提供 `--schema`，从当前 Core 发现准确合同。
使用 `--input FILE`、`--input -` 或 `--input-json JSON` 提供输入。
`--json` 输出完整紧凑 JSON；二进制内容保存为文件，不做 Base64 编码。
`--output-dir DIR` 显式保存完整结果，stdout 返回入口文件路径。

## 发现与管理

先发现 exact type、method 或 schema，再提交它所描述的输入。例如：

```sh
inkcre-cli source types --json
inkcre-cli source create --type SOURCE_TYPE --schema
inkcre-cli source create --type SOURCE_TYPE --input source.json
inkcre-cli source collect 42 --input-json '{}'
inkcre-cli job wait 17 --for 10s --json
inkcre-cli job abort 17
inkcre-cli cron create --job-type core.source.collect.v1 --schema
inkcre-cli agent tools --json
inkcre-cli ai models --json
inkcre-cli config schemas --json
```

这里的 ID 仅为示例，应使用实际创建回执或查询返回的 ID。`source collect`、`source backfill` 和
`organization ruminate` 创建 Job，而不是在 CLI 或接入 Core 中同步执行。`job wait --for 10s` 最多观察
十秒，可能返回仍为 pending/running 的记录；停止观察不取消 Job。`job abort` 请求 best-effort 停止，
`abort_requested: true` 不代表执行端已经完成清理。只有后续记录才能说明实际结果。

`connection` 只管理本机连接，`config` 管理远端 deployment config；Agent definition 由 `agent` 管理，
模型目录由 `ai` 发现。Extension 配置和运行目标使用 `extension`，不混入 connection。

## 管理扩展

从部署的 Registry 或发布者的 GitHub Release 取得发行版本，把以下示例中的 `VERSION` 替换为该值：

```sh
inkcre-cli extension select inkcre/rss --distribution python --version VERSION
inkcre-cli extension status inkcre/rss --json
inkcre-cli extension enable inkcre/rss
inkcre-cli extension status inkcre/rss --json
```

首次选择尚未安装的 Python wheel 会触发进程重启，等同一接入地址恢复后再继续启用。观察 `status` 中的精确选择、启用意图和运行状态。`select`、`enable`、`disable` 和 `unselect` 支持 `--peer PEER_ID` 指定目标；观察状态时须连接要检查的 Peer。Web Peer 使用 `module_federation` 分发。

GitHub 发行通过 `--source-repository https://github.com/OWNER/REPO` 指定。省略来源沿用当前选择，`--registry` 指定部署的 Registry。

`extension get` 读取共享标识和配置。`extension config update COORDINATE --schema` 读取接入 Peer 发布的配置 schema；如果刚选择的版本还没有发布 schema，先启用一次再查询。取消当前 Peer 的选择时先执行 `extension disable`，再执行 `extension unselect`；共享配置与已采集信息会保留。需要支持 Extension v2 的 REST 接入端，旧 `install/uninstall` 接口已退出 CLI。

## Agent Query

Agent Query Sink 用 AI 组合已有 info-base 检索、Resolver 读取和图导航，并通过异步 Job 交付答案。先从
`ai models` 取得模型 ID，再采用
[推荐 Agent definition](https://github.com/InKCre/impl-py/blob/main/docs/30-unit-tdd/agent-query-sink.md#definition-and-result-contract) 创建 Agent：

```sh
inkcre-cli agent create --input agent-query-agent.json --json
inkcre-cli sink create --type core.agent-query.v1 --schema
inkcre-cli sink create --type core.agent-query.v1 \
  --input-json '{"nickname":"query","config":{"agent":1}}' --json
inkcre-cli sink enable 1 --json
inkcre-cli query --sink 1 --schema
inkcre-cli query --sink 1 '哪些材料讨论了 Agent 工具边界？' --timeout-seconds 300 --json
inkcre-cli job wait 1 --for 10s --json
```

示例 ID 必须替换为前一步回执中的实际值。`query` 的成功回执只表示 Job 已持久化；使用 `job wait` 或
`job get` 读取最终 status，并从 `state.result.answer` 和 `state.result.references` 取得回答与依据。Sink disable
会撤下该实例的动态 query route，但不取消已经领取的 Job。

## 输出与续读

结果写 stdout，命令错误写 stderr。退出码 0 表示命令成功，1 表示远端/IO/部分结果失败，2 表示本机输入
错误，130 表示观察被中断。读取一个状态为 failed 的 Job 仍是成功读取，脚本应检查 Job 的实际 status。
批量读取与混合 recall 保留各项结果，不因一项失败丢弃其它成功项。

支持分页的目录使用 `--limit`、`--cursor` 和返回的 `next_cursor`；CLI 不自动翻页。
检索仍保留各模式自身的 limit 和结果结构，混合 recall 不融合排名。

人类可读输出过长时显示摘要和完整文件路径；`--json` 不截断、不 pretty-print。
二进制自动保存为文件；显式 `--output-dir DIR` 导出的入口 JSON 使用相对文件引用，整个子目录可以搬移。
这些是同一次 HTTP 响应的本地文件，不是新下载会话，也不会再次调用 Resolver。

源码开发、验证与发布见 [CLI 开发指南](https://github.com/InKCre/impl-py/blob/main/cli/docs/development.md)。
