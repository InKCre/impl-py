# 查询邮件往来记录

在兼容的 Peer 上启用 Mail 扩展（0.10.0 起支持往来查询，当前 SDK 要求见 [pyproject.toml](../../pyproject.toml)），给 MCP Sink 授予 Mail 读取权限。使用 `query_extensions` 查询已收录的邮件与地址信息。查询只读取信息库中已有的邮件和参与者关系，无需 IMAP 连接或写入权限。

先通过 `help("mail")` 检查可用函数。已有明确的邮件地址 Block ID 时，可读取原始地址。例如把 42 和 57 换成已经确认的 Mail EmailAddress Block ID。

```python
mail_addresses({"blocks": [42, 57]})
```

返回 `addresses` 中的 `block` 和 `address`，不存在、无有效地址内容或属于其他解析器的 Block ID 列在 `missing` 中。一次可查询最多 100 个 ID。

也可以直接提供邮箱地址或使用上一步返回的地址，按下列方式查询往来邮件。

```python
mail_correspondence({
    "addresses": ["alice@example.org", "bob@example.org"],
    "since": "2026-01-01",
    "before": "2027-01-01",
    "limit": 25,
})
```

地址匹配保留本地部分的大小写，并规范化域名。默认查询邮件中的 `from`、`to` 和 `cc`；需要时可显式指定 `roles`，包括 `sender`、`reply_to` 或 `bcc`。日期范围基于邮件声明的 Date，按 UTC 日期判断，缺少时区时按 UTC 解释。`since` 当日计入、`before` 当日排除。有日期边界时会略过缺少日期的邮件。

结果中每封邮件按 Email Block ID 去重，包含 `block`、`message_id`、`subject`、`authored_at` 以及 `participants`。每条匹配的参与者证据包含 `role`、`order`、`display_name`、`address`、`relation`（参与关系 ID）和 `address_block`（邮箱地址 Block ID）；这些字段可用于追溯邮件中的原始关系。地址匹配只说明该地址出现在记录的邮件角色中，人员身份仍需单独确认。

结果按 Email Block ID 倒序。每一页最多检查 100 个与查询地址有入边关联的邮件块，`limit` 默认为 25。日期或角色过滤可能使该页较短，甚至为空。只要 `next_cursor` 非空，就保留相同地址、角色和日期条件，并将其作为下次查询的 `cursor`。`next_cursor: null` 表示已检查全部候选邮件。
