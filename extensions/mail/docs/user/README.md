# Mail 使用指南

[接入邮箱](https://inkcre.dev/guide/sources/mail) · [邮件与刊物边界](../../../../docs/30-unit-tdd/mail-extension.md)

## 管理已收录的邮件列表

在刊物归档中查看列表标识。邮件服务可能只声明了公司名或域名。给列表设置常用名，就可以在词法索引更新后用新名字检索，原始名称和标识仍然保留。

有些自动通知也会声明 List-ID。要保留这些邮件并按普通邮件阅读，可以对整个列表关闭刊物阅读。已归档和后续收到的邮件都会使用普通正文，附件和原文不变。重新启用时不用再连接邮箱。此选择对库中相同列表标识的所有投递生效，不改变邮箱订阅、采集范围或已读状态。要跳过整个文件夹，请在邮件来源的 `excluded_mailboxes.names` 中填写完整路径，子文件夹需要单独指定。

### 通过 CLI 操作

先确认连接和 Mail 版本。更新所有读取该信息库的 Mail 插件后再使用管理功能。旧版本的读取器可能无法解释新设置。示例中的 42 是邮件列表块的 ID，应换成自己的列表块 ID。

```sh
inkcre-cli job types extensions.mail.manage_mailing_list.v1
inkcre-cli job create --type extensions.mail.manage_mailing_list.v1 \
  --input-json '{"parameters":{"block":42,"display_name":"Studio Dispatch","as_newsletter":true}}'
```

用 `inkcre-cli job get <任务编号>` 核对任务是否完成。每次同时提交两项选择。将 `display_name` 设为 `null` 可恢复声明名，将 `as_newsletter` 设为 `false` 可切回普通邮件。
