# CalDAV 日历、任务与回写

原生账户、集合与对象身份决定同步与权限。共享保存的日程和任务可独立查看；客户端账号与外部服务器不因此取得部署权限。同一信息在日历读取和任务工具里的展现应保持原义。

## Nextcloud 异步回写

本地受理与远端成功可分别失败。异步回写以原账号及条件校验远端对象，无法确认时核对最新版本，不将冲突静默覆盖。等待回写和远端拒绝要保留原资料与可恢复的本地输入。

遇到短暂网络故障或 HTTP 500、502、503、504，当前作业等待 1 秒，最多再尝试一轮，仍受 60 秒作业时限约束。PUT 结果不明时先读回原地址。若远端已是目标正文且返回强 ETag，直接确认成功。若远端仍是已确认的版本，则用读回的强 ETag 重试。初次创建未送达时仍用 `If-None-Match: *`。412 或远端独立修改、删除会停止写入。

已失败的作业不会自动重新入队。后续编辑或手动重试遇到结果未知的历史写入时，若远端正文精确命中该次写入，也可以用读回的强 ETag 继续写。已知冲突只有在双方正文完全一致时才能恢复。无法核验时需要对账。

在绑定目标 Core 的运维进程中调用 `await extensions.caldav.writeback.retry_writeback(job_id)`。传入当前失败的回写 Job ID。返回新 ID 后查新 Job 的 `state.result`，只有 `applied` 表示确认成功。返回 `None` 表示没有排入新任务，应先确认原任务是否仍为该资源当前的失败记录。

## 多端同步

服务端负责条件写入、持久化及增量下发。验收时核对 GET 的正文和强 ETag，并从旧令牌发起 REPORT 检查变更。客户端决定何时拉取、如何处理冲突和何时更新本地视图。某个 Apple 进程读到资源不代表提醒事项已应用。客户端同步成功也不能证明本地修改已上传。

- 对已存在的单个资源执行 PUT 时，若既没有 If-Match 也没有 If-None-Match，返回 428。客户端应先 GET 并核对远端改动，再用当前强 ETag 提交仍需保留的编辑。使用旧版本或以 If-None-Match: * 重建已有资源，仍返回 412。两种拒绝都不会覆盖已有数据。
- 单资源 PUT 成功且服务端保存的字节与请求正文一致时返回 ETag。正文经过规范化或沿用既有正文时，客户端可用 GET 取回保存后的正文与 ETag。观测事件仍记录保存后的版本，可用 `put.etag_returned` 核对当次 PUT 响应是否已提供 ETag。[RFC 4791 §5.3.4](https://www.rfc-editor.org/rfc/rfc4791#section-5.3.4)
- 排查备注丢失时，查看 `caldav.exchange` 中 PUT 的 `conflict.condition`。可区分缺少版本条件（missing）、仅限新建（create）、指定版本（version）、If-Match 通配符（wildcard）及其他形式（other）。小型单任务还会记录 `differing_fields` 和拒绝时的版本。日志不含备注原文，无法据此重建丢失的文字。旧日志缺少 `if_match` 也无法单独证明请求未带条件。
- 小型单任务的变化类别单独标记创建时间（`creation-time`）、日历制式（`calendar-scale`）和修订序号（`sequence`）。其余未分类属性统一记为 `other`。这些类别均不附带属性的值。
- 已通过条件检查的 VTODO 若只改变修订时间、生成软件标识或显式声明默认公历，保留已有正文、ETag 和同步令牌。排序、提醒、日期和未知字段均可能承载用户意图，即使客户端自动改写也要保留。旧版本提交仍返回 412，不在后台合并被拒的请求或重放旧正文。
- 服务端在 PostgreSQL 内按集合保留最近 16 个已下发版本的成员指纹。连接同一数据库的实例在重启或切换后仍可按令牌报告新增、变更和删除。当前 v2 令牌仍可用，无法核验的旧令牌返回 `403 valid-sync-token`，客户端应重新获取清单。升级前只存于内存的旧历史仍可能触发一次重读。
- 在 `caldav.exchange` 中看 `inkcre.caldav.sync`。空令牌成功记为 `initial`，携带令牌成功记为 `incremental`。仅当 403 明确包含 `valid-sync-token` 时记为 `invalid-token`。其下的 `rejection_reason` 区分前缀不识别、格式错误、版本被拒和未分类。版本被拒本身无法证明快照已淘汰。
- 对格式合法的令牌，用 `inkcre.caldav.path_key` 和 `inkcre.caldav.sync.request_token_key` 在此前 PROPFIND 或 REPORT 的 `inkcre.caldav.sync.returned_tokens` 中查找同一对摘要。每次最多保留 32 对，超过时标记 `returned_tokens_limited`。事件不记录令牌原文。摘要命中说明该版本曾在该集合下发，无法区分同类客户端的不同设备。
- `calendar-query` 按资源和依赖的版本复用正文。无关联属性的规范日历可直接使用已序列化的内容。简单组件过滤只需识别组件行，时间范围等复杂条件保留完整解析。对照同一集合 REPORT 的 `inkcre.caldav.cache_hits` 和 `inkcre.caldav.cache_misses`，按过滤前扫描的资源数计，未命中包括不能缓存的外部附件。比较耗时时同时核对成员、ETag 和过滤结果。

## 单次修正任务完成时间

用原 DAV 账号 GET 目标任务，核对 UID、内容、是否曾重新打开和实际完成时间。要补回一次勾选或纠正重做操作留下的时间，向**原资源地址**发 PATCH。每次只处理一条，使用刚核对过的强 ETag。完成时间由调用者提供。可参考冲突日志中的请求时间，但日志不能替用户决定最新意图。

```http
PATCH /caldav/inkcre/tasks/example.ics HTTP/1.1
Authorization: Basic <原 DAV 凭据>
If-Match: "<GET 返回的强 ETag 值>"
Content-Type: application/json

{"completed_at":"2026-12-14T15:32:11+08:00"}
```

只接受带时区、精确到秒的时间。服务在同一个写事务中检查版本，把 VTODO 的 STATUS 设为 COMPLETED、PERCENT-COMPLETE 设为 100、COMPLETED 设为指定的 UTC 时间。其余内容沿用当前资源。204 返回保存后的 ETag，读回核对即可。已有 Nextcloud 绑定按原规则异步回写，204 只确认本地结果。

缺少 If-Match 返回 428，通配符、弱标签或多个版本返回 400，版本变化返回 412。重新 GET 并核对后再决定是否修正。已删除的资源不会重建。已取消、重复、多人调度、非任务或包含多个主体的资源不适用，返回 409。
