# 对外 MCP

授予访问前先确定用于哪份信息库、交给哪个客户端以及它能读取或执行哪些操作。实际入口使用受信 HTTPS。停止外部操作后收回专用访问，在原客户端验证旧权限不再可用。

[对话客户端用户指南](https://inkcre.dev/guide/sinks/chatgpt)

## 开放扩展程序

先在同一个 Peer 安装并启用目标扩展，再更新该 MCP Sink 的配置。下例为会计扩展授予读写访问。只读访问可省略 `write` 或设为 `false`。省略 `extensions` 时，Sink 继续提供原有工具。

```json
{
  "pat": "<MCP Sink 的专用 PAT>",
  "extensions": {
    "inkcre/accounting": {"write": true}
  }
}
```

ChatGPT 使用 `query_extensions` 运行只读 Python。先运行 `help()` 查看已开放的扩展，再运行 `help("accounting")` 查看指南及函数签名。需要修改数据时使用 `run_extension_action`，提交脚本、供用户核对的一句话 `summary` 和 `idempotency_key`。操作结果不明确时，用同一个键和完全相同的脚本重试。幂等回执保留 30 天，过期后同一个键按新操作执行，后续写操作会顺带清理过期回执。脚本单次执行，最后一个表达式返回 JSON 值。

### 公网下载

将 Core 进程的 `MCP_PUBLIC_BASE_URL` 设为公网 HTTPS 基地址，例如 `https://inkcre.example.com`。隧道或反向代理需要让浏览器访问同一 Peer 的 `/sinks/{id}/extension-download`，并保留原始查询串。代理访问日志应省略查询串。Core 的公网地址来自该部署配置。

导出链接默认 15 分钟内有效，无需登录。文件保存在生成它的 Sink 实例中，部署多副本时将下载路由到同一实例。重启 Peer 或停用 Sink 后，重新运行导出以取得新链接。
