# 对外 MCP

授予访问前先确定用于哪份信息库、交给哪个客户端以及它能读取或执行哪些操作。实际入口使用受信 HTTPS。停止外部操作后收回专用访问，在原客户端验证旧权限不再可用。

## 检索无结果或标签读取慢

先检查 `query` 的 `errors`。本地词法检索为空时，`lexical_index_coverage` 给出同一筛选范围内的块总数、缺失数和过期数。若覆盖信息为 `null`，此次覆盖统计失败。用 `lexical_index_status` 核对全库和自动维护任务。个别块未索引时，其余块仍可检索。

只需浏览名称时，给 `query` 提供精确的 `filters`、`labels_only=true` 和 `limit=100`，省略检索词和 `features`。按 `next_cursor` 翻页。每行保留 ID，标签最多 256 个字符。索引缺失或已过期的行返回空值。需要完整标签时可批量调用 `get_label`。

在观测后端按时间窗和 `mcp.tool` 查工具名、Sink ID、检索方式、耗时、批量大小和结果计数。标签计数表示请求中的 `get_label` 次数。启用 HTTP 追踪时，可按同一 trace 找到 `http.server` 的路径模板 `/sinks/{sink_id}/mcp`、状态码和总耗时。一次工具调用只覆盖服务器执行时间。请求之间的间隔需要与客户端记录对照。工具事件不记录检索词、脚本、标签或游标。

自动维护若只剩上一轮已报告 HTTP 403、404 或 410 且未改动的块，下一轮最多延后至上次完成后六小时。出现其他待处理块或编辑时仍按常规调度，届时可能一起重试。手动维护不受此延迟影响。

[对话客户端用户指南](https://inkcre.dev/guide/sinks/chatgpt)

## 开放扩展程序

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

用 `read_blocks` 的 `solved` 模式读取邮件附件。它会在需要时从邮件源取回附件，并返回关联的文件块 ID。结果中的文字和 JSON 在 64 KiB 的单项预算内直接返回。超预算的正文以普通资源 URI 表示，关联文件的 ID 与可用元数据仍在结果中。二进制内容（含图片）也以 URI 表示，客户端可按需调用 `resources/read`。显式调用 Resolver 方法时保留原有资源链接。

在 Sink 的 `extensions` 添加 `"inkcre/core": {"write": true}`。这是内置授权项，可直接使用。用 `query_extensions` 执行 `help("core")` 发现函数。给 `run_extension_action` 提交以下参数，其中 `123` 可以是 ZIP 文件块 ID，也可以是已取回的邮件附件块 ID。若提示没有关联文件，先用 `read_blocks` 读取该附件的 `solved` 内容，再用返回的文件块 ID 重试。若发现多个文件，选定其中一个文件块 ID 后再试。

```json
{
  "script": "core_extract_zip({\"file\": 123})",
  "summary": "解压这份账单附件",
  "password": "<用户提供的解压密码>"
}
```

明文 ZIP 可省略 `password`。若工具提示需要密码，请在对话中请用户提供，然后填入 `password` 字段。若密码错误，请用户核对后再提交。密码字段仅供这次解压使用，脚本和摘要中应省略密码。InKCre 不把此字段写入块、任务、应用日志或追踪记录。客户端仍能看到它提交的参数。响应的 `files` 包含文件块 ID 和文件名。使用前检查 `complete`。解压件被删除时，响应标出不完整和已知的缺件数。重新提供密码可补齐缺件，保留现有文件块。沿 `core.zip.member` 可回到原 ZIP。

支持存储或 Deflate 压缩的普通 ZIP、ZipCrypto 和 WinZip AES。每份 ZIP 最多 128 个成员，输入和单个文件上限均为 16 MiB，展开后合计上限为 32 MiB。文件名只用来显示。
