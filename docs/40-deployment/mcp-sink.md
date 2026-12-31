# 对外 MCP

授予访问前先确定用于哪份信息库、交给哪个客户端以及它能读取或执行哪些操作。实际入口使用受信 HTTPS。停止外部操作后收回专用访问，在原客户端验证旧权限不再可用。

## 检索无结果或标签读取慢

先检查 `query` 的 `errors`。本地词法检索为空时，`lexical_index_coverage` 给出同一筛选范围内的块总数、缺失数和过期数。若覆盖信息为 `null`，此次覆盖统计失败。用 `lexical_index_status` 核对全库和自动维护任务。个别块未索引时，其余块仍可检索。若返回 `content_pending_count`，这些文件已有当前版本的名称或属性，正文仍待处理。可从最近的维护任务查看失败原因。词法作业向 MCP 返回经过白名单校验的 HTTP 状态和原件读取原因码，未知异常仍统一显示为 `projection_failed`。媒体索引用 `media_index_status` 先查各原因数量，再带 `reason` 分页列出 Block 和重试时间，见[原件读取诊断](../30-unit-tdd/media-retrieval.md#原件读取诊断)。自动维护会重试，原件的临时故障不会用空正文覆盖同一版本的成功结果。

本地词法检索支持用空格隔开多个关键词。例如，`检索 向量` 能匹配标题中的“图书检索实验”和同一块正文中的“计算向量相似度”。完整短语仍有独立的排名权重。精确的 Resolver 和 Storage 筛选仍然只匹配块本身。

采集建立的引用可以指向外部存储。已启用的索引会按能力读取原件，词法索引保留可检索文本，分段语义索引复用对应版本的标题和文本，媒体索引可以另行取样。索引不会为此归档原始文件。浏览结果、图检索候选和关系两端的文件标题使用文件名或同一版本的索引，无可用标题时结果页保留块引用。显式读取、解析原件仍可能访问存储。

只需浏览名称时，给 `query` 提供精确的 `filters`、`labels_only=true` 和 `limit=100`，省略检索词和 `features`。按 `next_cursor` 翻页。每行保留 ID，标签最多 256 个字符。索引缺失或已过期的行返回空值。需要完整标签时可批量调用 `get_label`。

文本检索的本地和外部结果各自返回 `next_cursor`，详见[检索分页和覆盖范围](../30-unit-tdd/mcp-sink.md)。`inkcre.mcp.next_page_count` 记录响应中仍可续查的结果集数量，含各来源或邻域。`mail.search` 的 `inkcre.mail.continuation` 标记本次是否为后续请求，`inkcre.mail.has_more` 标记是否还有未检查的候选。空页和覆盖不完整都不能单独说明候选已耗尽。

### 从一次请求定位问题

1. 按时间窗和 Sink ID 找到 `mcp.tool`，也可查工具发现 `mcp.discovery` 和资源读取 `mcp.resource`。用 `inkcre.request.id` 关联 `http.server`，它与响应头 `X-trace-ID` 相同。多个并发请求可以共用同一条分布式 trace。若调用还未进入工具，先按路径模板 `/sinks/{sink_id}/mcp` 检查 HTTP 状态、认证和传输错误。
2. HTTP 200 只表示请求得到了响应。看工具的 `outcome` 区分成功、部分失败（`partial`）、失败（`error`）和取消。查 `inkcre.mcp.stage`、`inkcre.mcp.error_code` 和可选的 `reason`。例如 `validation`、`invalid_arguments` 和 `missing_features` 表示文本检索未指定检索方式，尚未访问索引。
3. 核对 `inkcre.mcp.result_count` 和 `inkcre.mcp.error_count`。前者是结果行数，可能包含失败行。后者还计入独立的检索分支和来源错误。多种错误同时出现时，主错误按次数选取，`inkcre.mcp.failures` 列出最多 12 组分类和次数。检索完成且零命中仍算成功。来源数、命中数和覆盖不完整的来源数分别记在 `source_count`、`source_hit_count` 和 `partial_count`（同一前缀）。来源声明覆盖不完整本身不算报错。
4. 排查慢调用时对照单次工具和 HTTP 的 `duration_ms`，以及 `inkcre.mcp.batch_size` 和 `inkcre.mcp.label_count`。后者表示同批请求中的 `get_label` 次数。请求间隔还需要客户端记录才能解释。
5. Linux 上启用数据库流量指标后，按 `inkcre.database.received_bytes` 排查大读取。它是 Core 从 PostgreSQL 连接接收的 TCP 字节数，含协议和事务开销，不含连接池建连和借出前的探测。同一请求的 HTTP 总量已包含工具、资源或发现事件，统计时只选一层。缺少样本时省略该字段，检测到采样中断时标记 `inkcre.database.incomplete=1`。不要把缺值当成零。
6. 扩展程序的工具事件还会按接收量列出前八个注册函数。例如 `inkcre.database.functions=notes_texts=3/4200,notes_add=1/80` 表示三次读取合计 4200 字节，一次添加接收 80 字节。共享事务中按串行调用的起止计数取差，函数之外的事务开销只计入总量。更多函数的种类数见 `inkcre.database.omitted_functions`。这些字段仅用于事件和追踪，函数名不进入指标标签。

诊断事件只保留已知分类和计数等元数据。未识别的来源错误码归入 `other`。不采集检索词、脚本、密码、标签内容、游标、资源 URI 或原始错误消息。请求标识不作为指标标签。

### 文件正文何时重试

同一版资料在自动词法维护中遇到 HTTP 403、404 或 410，会等六小时再试。其他暂时失败等五分钟。等待期间，保存新笔记不会让这些旧文件重读，编辑失败的资料则可在下次维护处理新版本。手动维护和重建仍可主动重试。

等待时间由数据库记录，作业只展示有限的故障样本。清除作业历史或调整样本上限都不会提前重试。排查时看资料是否已更新、解释器是否已加载和文件是否仍可取得。等候结束后还要等有能力的 Peer 执行维护。

### 连接失败时查什么

在 `http.server` 上按请求 ID 查 `inkcre.mcp.client`。个人隧道为启动探测和发现请求标记 `tunnel_discovery`，转发请求标记 `tunnel`，部署验证脚本标记 `deployment_check`，其余为 `unmarked`。这些标记仅帮助定位调用方，任何客户端都可伪造，不能用于授权。

`inkcre.mcp.stage` 区分认证、HTTP 传输和 JSON-RPC 协议错误。POST 400 可按 `inkcre.mcp.error_code` 区分请求媒体类型、JSON 解析、参数和协议版本等问题。406 的 `accept_json` 或 `accept_sse` 表示需要接受 JSON 或事件流。HTTP 200 也可能携带 JSON-RPC 错误。优先看探测之后同一时间段的工具调用和就绪状态。

仅记录已知方法和协议版本的分类。请求和 JSON 响应分别最多检查 8 KiB，超过上限时跳过对应的 JSON 解析，保留 HTTP 层信息。没有方法名时也可能是鉴权或协商提前结束。对照 [邮件搜索诊断](../30-unit-tdd/mail-extension.md#实时搜索) 可继续定位外部调用。

[对话客户端用户指南](https://inkcre.dev/guide/sinks/chatgpt)

## 只授权指定账簿

个人和公司共用一个 Peer 时，分别创建 `core.mcp-extension.v1` Sink，每个使用不同的专用 PAT。先通过受信的 Peer 管理接口确认账簿块 ID，再向 `POST /sinks` 提交以下内容。示例只允许读取账簿 123。

```json
{
  "type": "core.mcp-extension.v1",
  "nickname": "个人账簿",
  "config": {
    "pat": "<新生成的独立 PAT>",
    "extension": "inkcre/accounting",
    "blocks": [123],
    "write": false
  }
}
```

在运行会计扩展的 Peer 调用 `POST /sinks/{sink_id}/enable`，把对应的 `/sinks/{sink_id}/mcp` 地址和 PAT 交给客户端。用 `query_extensions` 运行 `accounting_books()`，核对只列出指定账簿，再运行 `help("accounting")`。如需写入，把 `write` 设为 `true`。设置多个账簿时，读写级别对所有列出的账簿相同。`blocks` 必须是非空的正整数数组。扩展未启用或旧版扩展不支持指定块授权时，不提供相应函数。

该入口只提供扩展脚本，不注册通用检索、图遍历、块读取、资源读取或其他扩展。可以查询分录和凭据引用，看到引用 ID 不会获得原件读取权。通过有权限的其他入口建立账簿、导入原始文件。导出报表生成的临时下载链接可由持有者使用，请按报表本身的权限保管。

原有 `core.mcp.v1` 的访问范围保持不变，省略会计扩展仍能通过通用工具读取账务块。切换时收回旧客户端曾持有的全库 PAT 和 Peer 凭据，核对它已不能访问旧入口。用 `PUT /sinks/{sink_id}/config` 替换完整的受限配置，或用 `POST /sinks/{sink_id}/disable` 停用入口。切勿与全库 Sink 共用 PAT。

## 开放扩展程序

在 `query_extensions` 中用 `help()` 查找扩展，`help("accounting")` 查看当前权限下的函数。类型较多时，帮助会先给出函数清单。用 `help("accounting", "validate_drafts")` 查看单个函数的参数和返回类型，或用 `help("accounting", "*")` 取回全部类型。只读授权下，单独查询写函数也不会返回其定义。

先在同一个 Peer 安装并启用目标扩展，再更新该 MCP Sink 的配置。下例授予一个扩展读写访问。只读访问可省略 `write` 或设为 `false`。省略 `extensions` 时，Sink 继续提供原有工具。

```json
{
  "pat": "<MCP Sink 的专用 PAT>",
  "extensions": {
    "<发布者>/<扩展>": {"write": true}
  }
}
```

ChatGPT 使用 `query_extensions` 运行只读 Python。先运行 `help()` 查看已开放的扩展，再运行 `help("<扩展>")` 查看指南及函数签名。需要修改数据时使用 `run_extension_action`，提交脚本和供用户核对的一句话 `summary`。脚本要么全部生效，要么全部不生效。没有收到结果时，先查询是否已生效，再决定是否重新提交。脚本单次执行，最后一个表达式返回 JSON 值。

脚本可以导出文件并取得[临时下载](downloads.md)链接，MCP 只传递链接。

## 解压 Core 文件块

先用 `read_blocks` 打开邮件。`mime_parts` 只列附件目录，文件名和类型在每项的 `solved_content.root` 中。选择其中的 `block.id`，再用 `read_blocks` 打开这个附件块。`results[0].content.content.block.id` 指向已经保存的文件。开信、读附件块和重读资源 URI 都不会向邮件源补取。

若打开附件块后 `results[0].content.content` 为 `null`，且你确实要从原邮箱下载并保存附件，用完整 MCP 入口的 `invoke_resolver_methods` 调用以下参数。这里的 `123` 是附件块 ID。仅授权账簿的入口不能读取邮箱。

```json
{"calls":[{"block":123,"method":"get_solved_content","arguments":{"materialize_missing":true}}]}
```

`results[0].result.content.block.id` 是文件块 ID。直接处理账单或解压时可以沿用附件块 ID。需要查看文件时，再把文件块 ID 交给 `read_blocks`。无法解析文件格式时，已保存的副本仍在。按用途选择读取方式。

| 目的 | 对文件块的操作 | 会发生什么 |
| --- | --- | --- |
| 查原始记录 | `read_blocks` 指定 `content="raw"` | 返回库中记录，可能是存储指针 |
| 取原件 | `read_blocks` 指定 `content="hydrated"` | 存储型文件先返回 `content.resource`，用 `resources/read` 打开才下载。不可用的存储会在此时报告错误 |
| 看格式与内容 | `read_blocks` 使用默认 `solved` | 解析器读取所需内容，可能访问远端存储。再打开原件会重新读取当前字节 |

`file_metadata` 记录保存时的属性，不能证明当前文件的大小和类型。`invoke_resolver_methods` 调用标准 `get_raw_content` 同样只提供原件链接。扩展自定义的方法按各自定义执行。

单项文字与 JSON 以 64 KiB 为内联上限，批量读取时逐项计算。`read_blocks` 默认的 `solved` 模式会把放不下的文字字段替换为资源链接，优先保留其余内容。若剩余结构仍放不下，整项返回链接。通过 `resources/read` 打开文字或二进制资源。资源返回当前可读取的内容。即使 URI 中保留了旧调用的参数，也不会再次请求补取。若升级后旧链接指向邮件内嵌的附件内容，请改用文件块 ID 重新获取。

在 Sink 的 `extensions` 添加 `"inkcre/core": {"write": true}`。这是内置授权项，可直接使用。用 `query_extensions` 执行 `help("core")` 发现函数。给 `run_extension_action` 提交以下参数，其中 `123` 可以是 ZIP 文件块 ID，也可以是已取回的邮件附件块 ID。若提示没有关联文件，按上一步补取后重试。若发现多个文件，选定其中一个文件块 ID 后再试。

```json
{
  "script": "core_extract_zip({\"file\": 123})",
  "summary": "解压这份账单附件",
  "password": "<用户提供的解压密码>"
}
```

明文 ZIP 可省略 `password`。若工具提示需要密码，请在对话中请用户提供，然后填入 `password` 字段。若密码错误，请用户核对后再提交。密码字段仅供这次解压使用，脚本和摘要中应省略密码。InKCre 不把此字段写入块、任务、应用日志或追踪记录。客户端仍能看到它提交的参数。响应的 `files` 包含文件块 ID 和文件名。使用前检查 `complete`。解压件被删除时，响应标出不完整和已知的缺件数。重新提供密码可补齐缺件，保留现有文件块。沿 `core.zip.member` 可回到原 ZIP。

支持存储或 Deflate 压缩的普通 ZIP、ZipCrypto 和 WinZip AES。每份 ZIP 最多 128 个成员，输入和单个文件上限均为 16 MiB，展开后合计上限为 32 MiB。文件名只用来显示。

通过 `read_blocks` 的 `solved` 模式读取文件时，`detected_media_type` 根据当前文件字节重新计算。ZIP 与 Office 文件共享签名，因此进一步读取目录结构以区分 ZIP、DOCX、XLSX 和 PPTX。识别目录无需解密成员。此前因相同签名而误报 Word 类型的 Core 文件块重新读取后即可获得正确的识别结果，已保存的邮件附件也可以直接读取。文件元数据中的 `media_type` 仍记录保存时的类型。浏览时可与字节检测结果分别查看。旧词法投影中的媒体类型会保留到下次重建对应索引。

### 读取文件中的纯文本

`core.file.v1` 的词法索引保留文件属性，并纳入可按 UTF-8 或 Unicode 字节序标记解码的纯文本。二进制文件仍可按名称和属性找到。升级到 `31284f85c9aa` 后，既有通用文件会在后续维护时重新检查。对这类文件块（包括 ZIP 解压后的 TXT 或 CSV），用 `invoke_resolver_methods` 调用以下参数读取首屏。其中 456 是实际文件块 ID。

```json
{
  "calls": [
    {"block": 456, "method": "get_text_page", "arguments": {"offset": 0}}
  ]
}
```

每页返回最多 8,000 个 Unicode 字符、`encoding`、`total_lines` 和 `next_offset`。把上一页的 `next_offset` 传入下一次的 `offset`，直到返回 `null`。偏移量以解码后的字符为单位。支持严格 UTF-8 及带 BOM 的 UTF-8、UTF-16、UTF-32，拒绝含非文本控制字符的内容。上述文本方法的文件读取上限为 16 MiB。小文件也可直接调用 `get_text`。

## 从名片查往来，按需启用人物整理

在同一个 Peer 上启用所需扩展。先核对 Core 的 Python Host SDK 和扩展声明。Mail 0.10.0 提供往来查询，最低需要 SDK 0.3.23。当前源码的要求见 [Mail 发布配置](../../extensions/mail/pyproject.toml) 中的 `host-sdk-version`。升级时先更新 Core，再更新 Mail。

把下列需要的项目合入目标 Sink 现有的 `extensions`。保留其他扩展的授权和原 PAT。不要把 PAT 贴进对话或日志。

```json
{
  "inkcre/caldav": {"write": false},
  "inkcre/mail": {"write": false},
  "inkcre/people": {"write": true}
}
```

- 查名片和邀请只需 CalDAV。增加 Mail 可按名片里的地址查已收录的往来邮件。两项都只读。
- 需要查看已确认的人物时再启用 People。仅查询可设 `write` 为 `false`。示例中的写权限用于创建人物、确认或撤销身份关系。不会自动把通讯录导入人物，也不提供发信操作。

更新后在实际客户端的 `query_extensions` 中执行 `help()` 核对可用函数。用 `caldav_contacts({"limit": 1})` 检查通讯录读取，再按[人物与身份指南](../../extensions/people/docs/global/index.md)选一张名片查邮件和邀请。结果页为空且仍有游标时继续读取。查询无需写入任何身份关系。

要暂停整理，先把 People 的写权限改为只读。要撤回访问，从该 Sink 的 `extensions` 移除相应项目并核对 `help()`。调整授权不会删除已有关系或改写通讯录。回退 Core 前先换回与目标 SDK 兼容的 Mail 版本，并为已保存的人物资料保留可用的读取版本。
