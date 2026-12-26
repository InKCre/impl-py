# Mail 使用指南

[接入邮箱](https://inkcre.dev/guide/sources/mail) · [邮件与刊物边界](../../../../docs/30-unit-tdd/mail-extension.md) · [往来记录](correspondence.md)

## 邮箱已读状态

新建邮件来源默认保留远端邮箱的已读和未读状态。普通采集采用 `ordinary_mark_as_seen`，历史回填采用 `backfill_mark_as_seen`，两项默认均为 `false`。如果希望采集后将未读邮件标记为已读，可以在来源配置中将对应项设为 `true`。

升级后，已有来源配置中明确保存的选择继续生效。旧来源若未保存 `ordinary_mark_as_seen`，将采用新默认值 `false`。希望继续在普通采集后标记邮件为已读时，可显式设为 `true`。

## 导入本地邮件归档

在安装了 Mail 扩展的 Python InKCre 主机上，使用本地操作员工具导入已导出的邮件。先确认当前 InKCre 运行环境配置指向要写入的信息库，准备好这一版本的 Python 依赖。在源码工作树中使用 PDM 运行，已安装的运行环境可直接使用其 Python。

```sh
pdm run python -m extensions.mail.import_archive /path/to/message.eml
pdm run python -m extensions.mail.import_archive /path/to/Maildir \
  --archive "个人历史邮件" --mailbox INBOX --apply
pdm run python -m extensions.mail.import_archive /path/to/export.mbox \
  --format mbox --archive "个人历史邮件" --mailbox Archive --apply
```

- 默认只预览本地文件的解析结果。程序使用当前 InKCre 应用配置，预览不连接或写入数据库。有成功和失败的混合结果也会逐封报告。
- 加上 `--apply` 后会自动创建或复用指定名称的离线 Mail Archive Source 和邮箱，默认名称分别为 `Local mail` 和 `Imported`。路径仅在本机命令中使用。离线 Source 无需 IMAP 帐户或 Pimalaya，也没有 IMAP 采集进度。
- 导入支持单封 RFC822 EML、单个 Maildir 的 `new` 和 `cur` 目录以及使用 From 分隔行和 mboxrd 转义的 mbox 文件。Maildir 的临时目录和子文件夹不含在当前导入范围内；目录和邮件文件中的符号链接会作为错误报告。Maildir 邮箱标记来自文件名，mbox 标记来自 Status 和 X-Status。
- 同一离线 Source 中按每封邮件的 SHA-256 识别相同字节，重复执行同样的导入会复用原来的邮件块，并更新邮箱成员的标记。同一消息 ID 下不同字节的邮件会分别保留，文件转码、头部变化可能产生不同哈希。
- 邮件正文、刊物、联系人和回信引用沿用 Mail 的资料图。附件和内联 MIME 内容在导入时写入 Source 的现有可写 Storage（默认使用部署的 Source Storage），以后读取无需保留导出目录。每封邮件的原始 EML 也作为独立文件块保存，通过 Email 块的 `content` 关系获取；相同原始字节共享文件块。mbox 中的原件是移除 From 分隔行和 mboxrd 转义后的邮件字节。
- 输出为 JSON Lines，每条邮件包含文件位置、哈希、正文和附件数量、诊断，以及适用时的邮件块 ID（`block`）和原件文件块 ID（`original`）。`parsed` 表示预览解析成功，`imported` 表示新归档邮件，`existing` 表示已有归档邮件复用，`error` 表示该邮件失败。末行是汇总；任一项失败则进程退出码为 1。失败诊断包含文件位置、失败阶段和错误类型，不输出数据库异常参数或私信内容。修复失败项后可重新执行，已成功的邮件会保留。

本工具供能访问部署配置和本地邮件文件的可信操作员使用，文件路径不能通过 Peer 或 Source 的远程命令传入。导入不会向邮箱服务发送命令，也不会根据本地文件缺失删除已归档邮件。

## 导出已归档的原始邮件

从本地导入报告取出需要保留的 Email 块 ID。在同一个可信 InKCre 主机执行命令，指定一个尚不存在的目标 Maildir 路径。可重复传入 `--block` 导出多封邮件。

```sh
pdm run python -m extensions.mail.export_archive /path/to/restored-Maildir \
  --block 42 --block 43
```

程序从归档 Email 所关联的原件文件读取保存的邮件字节，逐封校验 SHA-256，然后建立新的 `cur`、`new` 和 `tmp` 目录。相同块 ID 在一次导出中只输出一次。邮件在所有归档邮箱中的标记一致时，导出支持的 Maildir 标记；标记冲突时按新邮件输出并报告冲突。

仅支持有离线归档成员关系与已保存原件的 Email 块。已有归档若缺少原件，可以用原始导出文件重跑本地导入补存。任何所选块缺少原件、有不一致的哈希或属于普通在线采集时，整次导出都会失败并报告块 ID。目标路径必须不存在，已有文件夹不受影响。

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

使用支持引用读取的 Mail 和 Python Host SDK 0.3.19 或以上的兼容版本。以下例子假定单期邮件块为 215。先离线查看直接引用。

```sh
inkcre-cli job create --type core.organization.expand-references.v1 \
  --input-json '{"parameters":{"block":215}}'
inkcre-cli job wait <任务编号> --json
```

在任务的 `state.items` 核对链接、用途（`role`）、目标种类（`kind`）、栏目和相邻文字。可以发现正文内联链接、发布说明中的 PR、贡献者主页、活动和推广。识别到的跟踪、退订与凭据地址会被跳过。同一标题在 HTML 和纯文本中指向两个不同的直达地址时跳过该推荐。此步骤只读取归档正文。

把示例地址替换成上一步的完整 `url`。省略 `urls` 会展开本期的直接推荐。补采 PR、内联引用、署名链接、推广或活动需要列出相应 URL。已保存的原件可以复用。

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

重提采集任务只补缺失的原件。重提摘要任务只处理没有当前摘要的原件。

## 为选定刊物开启自动整理

在刊物归档找到刊物块 ID。自动规则按刊物块生效，只处理普通收信首次归档的新一期。历史回填可以用上面的显式任务。下面为 42 号刊物开启自动补采，每期最多选 8 条，并用模型 3 为已取得的原件生成摘要。

```sh
inkcre-cli config replace core.organization.reference-expansion \
  --schema-id core.organization.reference-expansion.v1 \
  --input-json '{"collections":{"42":{"max_references":8,"summary_model":3}}}'
```

默认选择 `recommendation` 用途下的 `web`、`repository` 或 `post` 类型。若刊物把原文放在段落内，可设置 `"roles":["recommendation","inline"]`。用 `kinds` 指定该刊物需要的目标种类。例如仅选 `web`，或明确增加 `pull_request`。可用 `hosts` 限定候选地址的域名和子域名。默认每期最多 10 条，可设置为 1 至 30。省略 `summary_model` 时只补采。自动采集沿用匿名网页读取，可复用已有原件。摘要可能产生模型费用。

使用 `inkcre-cli config get core.organization.reference-expansion` 查看当前规则。`replace` 会替换整个配置，向已有配置加刊物时保留其他刊物的规则。移除该刊物的规则后，尚未执行的展开任务会跳过它。

在展开任务的 `parameters.block` 查看来源邮件，在 `state.items` 查看所选链接和失败原因。若派发了摘要任务，`state.summary_job` 指向该任务。可从原邮件显式补采失败链接，再手动请求摘要。
