# Mail Extension

Mail 通过 IMAP 采集邮件，保留正文、参与者、邮箱归属、标记、回复关系和附件元数据。
普通采集面向 Source 创建之后的邮件；历史邮件使用显式 backfill Job 导入。

带有桌面端实际截图的操作说明见 [Newsletter 阅读指南](docs/global/index.md)。
其中包括所需的 Mail 分发版本、搜索与往期阅读，以及旧邮件需要执行的回填和索引重建。

使用 `inkcre-cli source create --type extensions.mail.source.Source --schema` 查询接入部署接受的配置。创建 Source 时可将以下配置示例改为你的 IMAP 设置：

```json
{
  "protocol": "imap",
  "parameters": {
    "host": "imap.example.org",
    "port": 993,
    "security": "tls",
    "username": "reader@example.org",
    "password": "application-password"
  },
  "ordinary_mark_as_seen": true,
  "backfill_mark_as_seen": false,
  "synchronize_deletions": false
}
```

Source 支持普通 collect/backfill Job 与 Cron；无需 Mail 专用创建接口。
默认排除 Drafts、Junk、Trash，可用 `excluded_mailboxes` 指定邮箱名称与 special-use 排除项。
附件和内嵌图片默认只采集元数据，用户显式读取时才获取内容。

完整数据与行为合同见 [Mail extension 设计](../../docs/30-unit-tdd/mail-extension.md)。
