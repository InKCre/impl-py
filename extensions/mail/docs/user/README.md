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

## 从一期刊物补采推荐原文

使用支持引用读取的 Mail 和 Python Host SDK 0.3.18 或以上的兼容版本。以下例子假定单期邮件块为 215。先离线发现推荐。

```sh
inkcre-cli job create --type core.organization.expand-references.v1 \
  --input-json '{"parameters":{"block":215}}'
inkcre-cli job wait <任务编号> --json
```

在任务的 `state.items` 核对候选的标题、栏目和链接。只使用能从归档正文识别的直达推荐。HTML 与纯文本的有效目标冲突时跳过该标题。某些刊物没有可识别的地址，广告也可能混入结果。无需原 Mail Source 在线。

把示例地址替换成上一步的完整 `url`。省略 `urls` 会展开本期所有直接推荐。已保存的原件可以复用。

```sh
inkcre-cli job create --type core.organization.expand-references.v1 \
  --input-json '{"parameters":{"block":215,"action":"collect","urls":["https://example.org/article"]}}'
```

默认匿名读取公开网页、纯文本、Markdown 或仓库页面的 README，不使用浏览器登录态。视频、登录墙和依赖脚本的内容可能读不到。若想获取 GitHub 原生仓库信息，可在 `parameters` 里给出 `"source":7`，其中 7 是你选定的 GitHub Source ID。只在选择的链接都是该来源支持的仓库首页时使用。不会把仓库变为已加星。

等待采集结束后，可以单独请求摘要。将 3 换成有权使用的模型编号。调用模型可能产生费用。只想概括某一篇时，将 `"references_of":215` 替换为 `"block":原文编号`。两个范围只能选一个。

```sh
inkcre-cli job create --type core.organization.summarize.v1 \
  --input-json '{"parameters":{"references_of":215,"model":3}}'
```

任务完成后检查每一项的 `status`。成功时 `original` 是原件编号，`summary` 是摘要编号。

| 状态 | 含义 |
| --- | --- |
| discovered | 已发现，尚无本期关联原件 |
| collected | 已关联原件 |
| summarized | 已有当前正文的摘要 |
| unsupported | 目标或所选来源暂不支持 |
| fetch_failed | 未取得原文，查看 reason |
| summary_failed | 原文已保留，查看 reason |

重提采集任务只补缺失的原件。重提摘要任务只处理没有当前摘要的原件。摘要不会触发采集。订阅、收信、定时计划与后续综合都不会因此改变。
