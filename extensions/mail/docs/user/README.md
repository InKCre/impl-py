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

需要 Python Host SDK 0.3.17 及支持补采的 Mail。先找到该期邮件块的 ID 和投递它的 Mail Source ID。例如 Source 为 7、邮件块为 215 时，用以下命令查看候选。这里用的是单封邮件，不是刊物列表块。

```sh
inkcre-cli source collect 7 --input-json '{"newsletter":{"issue":215}}'
inkcre-cli job wait <任务编号> --json
```

此步只读库中已保存的刊物正文，不连接邮箱、打开网站或调用模型。查看任务的 `state.items`，核对标题、栏目、编者说明和直达链接。标题或列表项里的明确推荐才作为候选。纯文本和 HTML 指向不同的有效目标时跳过该标题。没有直达链接的期次可能返回空列表。发现逻辑不能保证识别每一种广告或跳转，请按需选择。

要补采单条，把下面的示例地址替换成结果里的完整 `url`。省略 `urls` 会尝试本期全部候选。明确指定 `summary_model` 才会把所获原文交给对应模型并可能产生费用。只想保存原文时省略它。

```sh
inkcre-cli source collect 7 --timeout-seconds 600 \
  --input-json '{"newsletter":{"issue":215,"action":"collect","urls":["https://example.org/article"],"summary_model":3}}'
```

`original` 指向独立保存的正文，`summary` 指向模型生成的摘要。任务完成只表示这一轮处理结束，请逐项核对 `status`。

| 状态 | 含义 |
| --- | --- |
| discovered | 已发现，尚未取得正文 |
| collected | 已保存原文，可以再请求摘要 |
| summarized | 原文和摘要都已保存 |
| unsupported | 暂不处理的媒体 |
| fetch_failed | 未取得可读原文，查看 reason |
| summary_failed | 已保留原文，摘要未完成，查看 reason |

重新提交同一期可复用已有原文和摘要。已成功的项目也可以再次用发现命令查看，失败原因在当次任务结果中。读取器只匿名获取公开网页、纯文本、Markdown 和 GitHub 仓库页面里的 README，不使用浏览器登录态，不递归采集。视频、登录墙、依赖执行脚本的页面或只提供文件下载的链接可能没有结果。默认收信和现有定时计划不会自动跟随链接。
